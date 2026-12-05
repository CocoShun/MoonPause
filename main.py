import sys
import subprocess
import os
import asyncio
import tempfile
import time
from typing import Any

# The decky plugin module is located at decky-loader/plugin
# For easy intellisense checkout the decky-loader code one directory up
# or add the `decky-loader/plugin` path to `python.analysis.extraPaths` in `.vscode/settings.json`
import decky_plugin
from settings import SettingsManager

# The Sunshine Flatpak installs its daemon as a systemd *user* unit. We
# follow that unit's journal to learn when a streaming client connects or
# disconnects.
SUNSHINE_USER_UNIT = "app-dev.lizardbyte.app.Sunshine.service"
# Legacy fallback: where Sunshine writes its own log file.
SUNSHINE_LOG_RELPATH = ".config/sunshine/sunshine.log"

def get_all_children(pid: int) -> list[str]:
    pids = []
    tmpPids = [str(pid)]
    try:
        while tmpPids:
            ppid = tmpPids.pop(0)
            lines = []
            clean_env = os.environ.copy()
            clean_env["LD_LIBRARY_PATH"] = ""
            with subprocess.Popen(["ps", "--ppid", ppid, "-o", "pid="], stdout=subprocess.PIPE, env=clean_env) as p:
                lines = p.stdout.readlines()
            for chldPid in lines:
                chldPid = chldPid.strip()
                if not chldPid:
                    continue
                pids.append(chldPid)
                tmpPids.append(chldPid)
        return pids
    except:
        return pids

class Plugin:
    # How long the legacy log fallback streams before the journal is
    # probed again.
    LOG_FALLBACK_SECONDS = 60
    # A journalctl that exits faster than this is treated as broken
    # rather than as "ran fine, reattach" - otherwise a journal that is
    # readable only by root makes the monitor loop spin on 1s restarts.
    JOURNAL_MIN_UPTIME_SECONDS = 5

    # Suspend/resume timing (kept as attributes so tests can shorten them).
    SUSPEND_SAFETY_SECONDS = 30
    RESUME_GRACE_SECONDS = 10

    def __init__(self):
        self.stream_monitor_task = None
        self.streaming_active = True
        self.sunshine_paused_appid = None
        self.suspend_resume_task = None
        # The most recent pid we successfully SIGSTOP'd, regardless of
        # which feature called pause() - overlay-pause, focus-loss,
        # pause-before-suspend, or our own sunshine handler. Currently
        # informational only (kept for debugging); the resume-on-wake
        # logic uses focused_pid/sunshine_paused_appid instead, since
        # this can get clobbered by concurrent background-app pauses.
        self.last_paused_pid = None
        # True from the moment logind announces an impending suspend
        # until a short grace period after it announces resume. While
        # true, the sunshine CLIENT DISCONNECTED handler must not
        # auto-pause anything - a suspend commonly drops the stream too,
        # and pausing here would race/fight with the built-in
        # overlay-pause / pause-before-suspend mechanisms that are
        # already responsible for this transition. The post-resume grace
        # period additionally absorbs a CLIENT DISCONNECTED line that
        # Sunshine wrote while the journal watcher was frozen during
        # suspend (journald hands it to us once we resume) and that only
        # gets processed after the resume handler already ran.
        self.system_suspending = False
        # Safety valve: if _on_resume never fires (dbus-monitor died,
        # missed the signal, etc), this guarantees system_suspending
        # doesn't stay stuck True forever, which would otherwise
        # permanently suppress streaming auto-pause.
        self.suspend_safety_task = None
        # Incremented on every suspend; the post-resume grace timer and
        # the safety valve only clear system_suspending if the suspend
        # they were created for is still the current one, so a stale
        # timer cannot clobber a newer suspend/resume cycle.
        self.suspend_generation = 0
        # Post-resume grace timer (10s). Scheduled instead of sleeping
        # inside _on_resume so the dbus loop keeps reading PrepareForSleep
        # events while the grace period runs.
        self.resume_grace_task = None
        # Pushed from the frontend (backend.ts) every time its own
        # focus-change handler identifies the currently-focused game.
        # Lets the streaming-pause handler and the suspend/resume
        # handler use the exact same notion of "the active game" as the
        # rest of the plugin, instead of deriving their own.
        self.focused_pid = 0
        # --- diagnostic instrumentation (1.0.7) -----------------------
        # Every pid tree we have SIGSTOP'd and not yet resumed. The
        # drift watchdog re-checks these so a resume that did NOT go
        # through pause()/resume() (an external SIGCONT, a Steam action,
        # a frontend path that bypasses the backend) shows up in the log
        # instead of silently unfreezing the game.
        self.stopped_pids: set[int] = set()
        self.drift_reported: set[int] = set()
        self.drift_task = None

    @staticmethod
    def _caller_label() -> str:
        """Short "who called me" label for the pause/resume trace lines.

        Internal calls (suspend handler, sunshine handler, ...) point at
        the main.py function that called us. Calls coming from the
        frontend through Decky's RPC bridge have nothing but asyncio
        frames above them, so they are labelled "decky-rpc" - the actual
        frontend-side decision is traced by log_frontend() instead.
        """
        try:
            frame = sys._getframe(2)
        except ValueError:
            return "unknown"
        fallback = frame
        for _ in range(10):
            if frame is None:
                break
            mod = frame.f_globals.get("__name__", "")
            if not mod.startswith(("asyncio", "uvloop", "concurrent.futures", "_asyncio")):
                return (
                    f"{os.path.basename(frame.f_code.co_filename)}"
                    f":{frame.f_lineno}:{frame.f_code.co_name}"
                )
            frame = frame.f_back
        return "decky-rpc"

    @staticmethod
    def _proc_state(pid: int) -> str | None:
        try:
            with open(f"/proc/{pid}/stat", "r") as f:
                data = f.read()
        except OSError:
            return None
        return data[data.rfind(")") + 2]

    @staticmethod
    def _proc_comm(pid: int) -> str:
        try:
            with open(f"/proc/{pid}/comm", "r") as f:
                return f.read().strip()
        except OSError:
            return "?"

    async def _watch_pause_drift(self):
        """Log when something resumes a tree we paused, without us doing it.

        We track the exact pids pause() stopped. While they should be
        stopped, any state other than T means an external SIGCONT (or a
        process exiting, which we ignore). This is how a mystery thaw
        gets a timestamp and a pid in the plugin log.
        """
        while True:
            try:
                for pid in list(self.stopped_pids):
                    state = self._proc_state(pid)
                    if state is None:
                        # Process exited - nothing to watch anymore.
                        self.stopped_pids.discard(pid)
                        self.drift_reported.discard(pid)
                        continue
                    if state != "T":
                        if pid not in self.drift_reported:
                            self.drift_reported.add(pid)
                            decky_plugin.logger.warning(
                                f"[pause-games] pause drift: pid {pid} "
                                f"({self._proc_comm(pid)}) is '{state}' but we "
                                "stopped it - something resumed it outside "
                                "pause()/resume()"
                            )
                    elif pid in self.drift_reported:
                        # It got stopped again (e.g. we re-paused the tree).
                        self.drift_reported.discard(pid)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                decky_plugin.logger.error(f"[pause-games] drift watchdog error: {e}")
            await asyncio.sleep(2)

    # Asyncio-compatible long-running code, executed in a task when the plugin is loaded
    async def _main(self):
        self.settings = SettingsManager(name="settings", settings_directory=decky_plugin.DECKY_PLUGIN_SETTINGS_DIR)
        self.settings.read()
        self.stream_monitor_task = asyncio.create_task(self.monitor_sunshine_stream_events())
        self.suspend_resume_task = asyncio.create_task(self.monitor_suspend_resume())
        self.drift_task = asyncio.create_task(self._watch_pause_drift())

    # Function called first during the unload process, utilize this to handle your plugin being stopped, but not
    # completely removed
    async def _unload(self):
        if self.stream_monitor_task:
            self.stream_monitor_task.cancel()
        if self.suspend_resume_task:
            self.suspend_resume_task.cancel()
        if self.suspend_safety_task:
            self.suspend_safety_task.cancel()
        if self.resume_grace_task:
            self.resume_grace_task.cancel()
        if self.drift_task:
            self.drift_task.cancel()

    # Function called after `_unload` during uninstall, utilize this to clean up processes and other remnants of your
    # plugin that may remain on the system
    async def _uninstall(self):
        pass

    # Migrations that should be performed before entering `_main()`.
    async def _migration(self):
        pass

    # -------------------------------------------------------------------
    # Sunshine stream event monitoring (journalctl)
    # -------------------------------------------------------------------
    # We used to tail ~/.config/sunshine/sunshine.log looking for "CLIENT
    # CONNECTED" / "CLIENT DISCONNECTED" lines. That is fragile: Sunshine
    # truncates or recreates the file on every restart (e.g. around system
    # sleep/resume, or after a client reconnect glitch), so a naive tailer
    # silently parks at an EOF that never advances again, and the path
    # itself depends on Sunshine's prefix/config.
    #
    # We now follow the journal of the Sunshine user service instead:
    #
    #   journalctl --user -u app-dev.lizardbyte.app.Sunshine.service \
    #              -f -n 0 --no-pager -o cat
    #
    # journald handles rotation and Sunshine restarts for us, and the unit
    # name is stable, so there is no inode/truncation bookkeeping left to
    # do. The old log tailer is kept below purely as a fallback for
    # systems where the Sunshine service is not a systemd *user* unit, or
    # where the user journal is not reachable from the plugin's
    # environment.
    # -------------------------------------------------------------------

    async def monitor_sunshine_stream_events(self):
        home_dir = os.path.expanduser("~")
        log_path = os.path.join(home_dir, SUNSHINE_LOG_RELPATH)

        # Consecutive journal attach failures. journalctl can exit right
        # after starting (unreadable user journal, rate limiting on the
        # user manager, ...). Retrying it in a tight 1s loop would spin
        # forever and flood the log, so after the first failure we keep
        # the log tailer running and back off the journal probe.
        failures = 0

        while True:
            attached = False
            try:
                attached = await self._watch_sunshine_journal()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                decky_plugin.logger.error(f"[pause-games] journal monitor error: {e}")

            if attached:
                # journalctl ran fine and then exited (journald or the
                # user manager restarted, the unit vanished, ...).
                # Reattach quickly; no need to involve the fallback.
                failures = 0
                await asyncio.sleep(1)
                continue

            failures += 1
            if failures == 1:
                decky_plugin.logger.warning(
                    "[pause-games] sunshine journal unavailable, "
                    f"falling back to {log_path}"
                )
            elif failures % 10 == 0:
                decky_plugin.logger.warning(
                    "[pause-games] still without a usable sunshine journal "
                    f"after {failures} attempts, keeping the log fallback"
                )

            # Keep streaming pause working via the legacy log tailer
            # while the journal is unusable.
            try:
                await asyncio.wait_for(
                    self._tail_sunshine_log_once(log_path),
                    timeout=self.LOG_FALLBACK_SECONDS,
                )
            except asyncio.TimeoutError:
                pass
            except asyncio.CancelledError:
                raise
            except Exception as e:
                decky_plugin.logger.error(f"[pause-games] log fallback error: {e}")

            # 2s, 4s, 8s ... capped at 60s. The first retry keeps the old
            # cadence; later ones stop a repeatedly-dying journalctl from
            # burning CPU.
            backoff = 2 if failures == 1 else min(2 ** min(failures, 6), 60)
            await asyncio.sleep(backoff)

    # -- journalctl helpers ---------------------------------------------

    @staticmethod
    def _journal_candidate_uids() -> list[int]:
        uids = [os.getuid()]
        # Plugins normally run as the desktop user. If the loader runs
        # them as root there is no /run/user/0 user manager to ask, so
        # fall back to the first real logind runtime directory.
        if uids[0] == 0:
            try:
                for name in sorted(os.listdir("/run/user")):
                    if name.isdigit():
                        uid = int(name)
                        if uid != 0 and os.path.exists(f"/run/user/{uid}/bus"):
                            uids.append(uid)
            except OSError:
                pass
        return uids

    @staticmethod
    def _journal_env(uid: int) -> dict[str, str]:
        env = os.environ.copy()
        env["LD_LIBRARY_PATH"] = ""
        env["XDG_RUNTIME_DIR"] = f"/run/user/{uid}"
        env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path=/run/user/{uid}/bus"
        return env

    async def _journal_unit_loaded(self, env: dict[str, str]) -> bool:
        # `journalctl --user -u <unknown unit>` exits 0 and prints nothing,
        # so it cannot tell "no such unit" apart from "no entries yet".
        # Ask the user manager for the unit's load state instead.
        try:
            process = await asyncio.create_subprocess_exec(
                "systemctl", "--user", "show",
                "-p", "LoadState", "--value", SUNSHINE_USER_UNIT,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
                env=env,
            )
        except Exception:
            return False

        try:
            out, _ = await asyncio.wait_for(process.communicate(), timeout=5)
        except asyncio.CancelledError:
            raise
        except Exception:
            return False
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()
        return out.decode(errors="ignore").strip() == "loaded"

    async def _watch_sunshine_journal(self) -> bool:
        for uid in self._journal_candidate_uids():
            env = self._journal_env(uid)
            if not await self._journal_unit_loaded(env):
                continue
            decky_plugin.logger.info(
                f"[pause-games] following sunshine journal "
                f"(uid {uid}, unit {SUNSHINE_USER_UNIT})"
            )
            return await self._follow_sunshine_journal(env)
        return False

    async def _follow_sunshine_journal(self, env: dict[str, str]) -> bool:
        # journalctl's stderr goes to a temp file rather than a pipe: a
        # pipe could fill up and block journalctl, and DEVNULL would throw
        # away the only explanation when it exits immediately (unreadable
        # user journal, bad unit name, ...).
        errlog = tempfile.TemporaryFile()
        try:
            process = await asyncio.create_subprocess_exec(
                "journalctl", "--user",
                "-u", SUNSHINE_USER_UNIT,
                "-f",        # follow
                "-n", "0",   # only new entries, like the old seek-to-end
                "--no-pager",
                "-o", "cat", # "[<ts>]: Info: CLIENT CONNECTED"
                stdout=asyncio.subprocess.PIPE,
                stderr=errlog,
                env=env,
            )
        except Exception as e:
            decky_plugin.logger.error(f"[pause-games] failed to start journalctl: {e}")
            errlog.close()
            return False

        started = time.monotonic()
        try:
            try:
                while True:
                    raw_line = await process.stdout.readline()
                    if not raw_line:
                        break
                    try:
                        await self._handle_sunshine_event(
                            raw_line.decode(errors="ignore")
                        )
                    except asyncio.CancelledError:
                        raise
                    except Exception as e:
                        decky_plugin.logger.error(
                            f"[pause-games] error handling journal line: {e}"
                        )
            finally:
                if process.returncode is None:
                    try:
                        process.kill()
                        await process.wait()
                    except Exception:
                        pass

            elapsed = time.monotonic() - started

            try:
                errlog.seek(0)
                err_text = errlog.read().decode(errors="ignore").strip()
            except Exception:
                err_text = ""
            if err_text:
                decky_plugin.logger.warning(
                    "[pause-games] journalctl stderr: " + err_text[:500]
                )

            if elapsed < self.JOURNAL_MIN_UPTIME_SECONDS:
                # Exited before it could deliver anything: treat it as
                # "journal unavailable" instead of "exited fine, reattach
                # in 1s" - the latter spins the monitor loop forever.
                decky_plugin.logger.warning(
                    "[pause-games] journalctl exited after "
                    f"{elapsed:.1f}s, treating the journal as unavailable"
                )
                return False
            return True
        finally:
            errlog.close()

    # -- legacy fallback: tail sunshine.log ------------------------------
    # Kept for systems where the unit above is not a user service. Same
    # inode/truncation detection as before: Sunshine can restart (around
    # sleep/resume, after a reconnect glitch, ...), which either truncates
    # sunshine.log in place or recreates it with a new inode, and a naive
    # "open once, seek to end, readline() forever" tail then parks at an
    # EOF that never advances again.

    async def _tail_sunshine_log_once(self, log_path: str):
        # Wait for the log file to exist (first boot, or Sunshine not started yet)
        while not os.path.exists(log_path):
            await asyncio.sleep(5)

        f = open(log_path, "r", buffering=1, errors="ignore")
        try:
            f.seek(0, os.SEEK_END)
            st = os.fstat(f.fileno())
            last_ino, last_dev = st.st_ino, st.st_dev
            last_pos = f.tell()

            while True:
                line = f.readline()
                if line:
                    last_pos = f.tell()
                    await self._handle_sunshine_event(line)
                    continue

                # No new data right now - before waiting, make sure the
                # file we have open is still the file that's being
                # written to.
                await asyncio.sleep(0.2)

                try:
                    path_st = os.stat(log_path)
                except FileNotFoundError:
                    # File disappeared entirely (mid-rotation). Bail out
                    # and let the outer loop wait for it to reappear.
                    return

                rotated = (path_st.st_ino != last_ino) or (path_st.st_dev != last_dev)
                truncated = path_st.st_size < last_pos

                if rotated or truncated:
                    decky_plugin.logger.info(
                        "[pause-games] sunshine.log rotated/truncated, reopening"
                    )
                    return  # outer loop will call this function again
        finally:
            f.close()

    async def _active_game_pid(self) -> int:
        """Resolve the game the user is currently playing.

        focused_pid comes from the frontend's focus-change handler, but
        that handler only fires on a focus *change*: after a plugin reload
        while a game is already focused, focused_pid stays 0 until focus
        moves again. Fall back to the last appid the frontend reported
        before the reload so streaming pause / resume-on-wake still work.
        """
        if self.focused_pid:
            return self.focused_pid
        appid = 0
        try:
            appid = int(self.settings.getSetting("lastFocusedAppid", 0) or 0)
        except (TypeError, ValueError):
            appid = 0
        if not appid:
            return 0
        return await self.pid_from_appid(appid)

    async def _handle_sunshine_event(self, line: str):
        # ---------------------------------------------------------------
        # CLIENT CONNECTED (Streaming Resumed)
        # ---------------------------------------------------------------
        if "CLIENT CONNECTED" in line:
            self.streaming_active = True
            decky_plugin.logger.info("[pause-games] sunshine CLIENT CONNECTED")

            # Resume ONLY the active game that was specifically paused by
            # Sunshine (tracked via self.sunshine_paused_appid). We do NOT
            # broaden this to "resume whatever happens to be paused" -
            # Python has no visibility into the frontend's sticky_state
            # (backend.ts's appMetaDataMap), which is the only source of
            # truth for "the user deliberately paused this and it should
            # stay paused." Resuming indiscriminately here would override
            # that on every stream reconnect.
            if self.sunshine_paused_appid is not None:
                game_pid = await self.pid_from_appid(self.sunshine_paused_appid)
                if game_pid != 0:
                    disabled_games = set(self.settings.getSetting("noAutoPauseSet", []))

                    if self.sunshine_paused_appid not in disabled_games:
                        if await self.is_paused(game_pid):
                            decky_plugin.logger.info(
                                f"[pause-games] CLIENT CONNECTED: resuming pid {game_pid} "
                                f"(appid {self.sunshine_paused_appid}) that we paused on disconnect"
                            )
                            await self.resume(game_pid)

                self.sunshine_paused_appid = None

        # ---------------------------------------------------------------
        # CLIENT DISCONNECTED (Streaming Ended)
        # ---------------------------------------------------------------
        elif "CLIENT DISCONNECTED" in line:
            self.streaming_active = False
            decky_plugin.logger.info("[pause-games] sunshine CLIENT DISCONNECTED")

            # A suspend commonly drops the stream too. If one is in
            # progress (or we're still in the post-resume grace period),
            # the built-in overlay-pause / pause-before-suspend
            # mechanisms already own pausing for this transition - don't
            # also pause here, or the two can race/fight each other.
            if self.system_suspending:
                decky_plugin.logger.info(
                    "[pause-games] CLIENT DISCONNECTED suppressed: system_suspending is True"
                )
                return

            # Refresh settings cache from disk
            if hasattr(self.settings, "read"):
                self.settings.read()

            # Query the exact setting key used by the React frontend ("autoPause")
            raw_auto_pause = self.settings.getSetting("autoPause", True)

            # Type-safe truthiness check for booleans, strings ("true"/"1"), and ints
            if isinstance(raw_auto_pause, str):
                is_auto_pause_enabled = raw_auto_pause.lower() in ("true", "1", "yes")
            else:
                is_auto_pause_enabled = bool(raw_auto_pause)

            # If autoPause is disabled in the UI, do not pause the game
            if not is_auto_pause_enabled:
                return

            # Pause the game the frontend currently considers focused -
            # the same signal setupFocusChangeHandler itself uses, kept
            # up to date via set_focused_pid() - rather than deriving our
            # own notion of "active" via a pgrep heuristic.
            game_pid = await self._active_game_pid()
            if game_pid and not await self.is_paused(game_pid):
                game_appid = await self.appid_from_pid(game_pid)
                disabled_games = set(self.settings.getSetting("noAutoPauseSet", []))

                if game_appid not in disabled_games:
                    if await self.pause(game_pid):
                        decky_plugin.logger.info(
                            f"[pause-games] CLIENT DISCONNECTED: paused pid {game_pid} (appid {game_appid})"
                        )
                        # appid 0 means "could not resolve" - don't store
                        # a bogus 0 for the resume-on-connect path.
                        self.sunshine_paused_appid = game_appid or None

    # -------------------------------------------------------------------
    # OS-level suspend/resume detection (systemd-logind)
    # -------------------------------------------------------------------
    # We deliberately do not rely on Steam's own frontend suspend/resume
    # observable for this - it's proven unreliable in practice (Valve
    # removed the m_bResuming field from SuspendResumeStore in a July
    # 2026 Steam Client update, which is the frontend's own resume
    # signal). logind's PrepareForSleep D-Bus signal is the standard,
    # OS-level suspend/resume notification on Linux: it fires with
    # argument `true` right before the system suspends, and again with
    # `false` right as it resumes. It's independent of Steam's UI
    # process entirely.
    # -------------------------------------------------------------------

    async def monitor_suspend_resume(self):
        while True:
            try:
                await self._watch_prepare_for_sleep()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                decky_plugin.logger.error(f"[pause-games] suspend/resume monitor error: {e}")
                await asyncio.sleep(5)

    async def _watch_prepare_for_sleep(self):
        clean_env = os.environ.copy()
        clean_env["LD_LIBRARY_PATH"] = ""
        process = await asyncio.create_subprocess_exec(
            "dbus-monitor", "--system",
            "type='signal',interface='org.freedesktop.login1.Manager',member='PrepareForSleep'",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=clean_env,
        )
        decky_plugin.logger.info(
            f"[pause-games] dbus-monitor started (pid {process.pid}), watching for PrepareForSleep"
        )
        try:
            awaiting_bool = False
            while True:
                raw_line = await process.stdout.readline()
                if not raw_line:
                    decky_plugin.logger.warning(
                        "[pause-games] dbus-monitor exited unexpectedly, restarting"
                    )
                    break  # dbus-monitor exited; outer loop restarts it
                line = raw_line.decode(errors="ignore")

                if "member=PrepareForSleep" in line:
                    awaiting_bool = True
                    continue

                if awaiting_bool:
                    awaiting_bool = False
                    stripped = line.strip()
                    if stripped == "boolean true":
                        await self._on_suspend()
                    elif stripped == "boolean false":
                        await self._on_resume()
        finally:
            if process.returncode is None:
                process.kill()
                await process.wait()

    async def _on_suspend(self):
        decky_plugin.logger.info("[pause-games] PrepareForSleep(true): suspend starting")
        self.suspend_generation += 1
        self.system_suspending = True
        if self.suspend_safety_task:
            self.suspend_safety_task.cancel()
        if self.resume_grace_task:
            # A suspend during the post-resume grace wins over the grace
            # timer; otherwise the timer would clear the new suspend's
            # suppression when it fires.
            self.resume_grace_task.cancel()
            self.resume_grace_task = None
        self.suspend_safety_task = asyncio.create_task(
            self._suspend_safety_reset(self.suspend_generation)
        )

    async def _suspend_safety_reset(self, generation: int):
        try:
            await asyncio.sleep(self.SUSPEND_SAFETY_SECONDS)
        except asyncio.CancelledError:
            return
        # A newer suspend owns the flag now, or the resume handler already
        # cleared it. Either way this timer is stale and must not touch
        # system_suspending.
        if generation != self.suspend_generation or not self.system_suspending:
            return
        decky_plugin.logger.warning(
            "[pause-games] no resume signal received within "
            f"{self.SUSPEND_SAFETY_SECONDS}s of suspend - "
            "clearing system_suspending as a safety valve"
        )
        self.system_suspending = False

    async def _on_resume(self):
        decky_plugin.logger.info("[pause-games] PrepareForSleep(false): resume detected")
        if self.suspend_safety_task:
            self.suspend_safety_task.cancel()
            self.suspend_safety_task = None

        # Deliberately do NOT clear system_suspending yet. Everything,
        # journald included, is frozen for the whole suspend duration, so
        # a CLIENT DISCONNECTED line Sunshine wrote during that window is
        # queued in the journal and only reaches the watcher sometime
        # after this handler runs (not necessarily before). If we clear
        # the suppression flag before that happens, that stale disconnect
        # line would see our just-resumed game as "currently unpaused" and
        # immediately pause it right back.

        disabled_games = set(self.settings.getSetting("noAutoPauseSet", []))

        async def resume_if_paused(pid: int, source: str) -> None:
            if not pid:
                return
            appid = await self.appid_from_pid(pid)
            if appid in disabled_games:
                decky_plugin.logger.info(
                    f"[pause-games] ({source}) pid {pid} (appid {appid}) is in noAutoPauseSet, skipping resume"
                )
                return
            if await self.is_paused(pid):
                decky_plugin.logger.info(f"[pause-games] ({source}) resuming pid {pid} (appid {appid}) on wake")
                await self.resume(pid)
            else:
                decky_plugin.logger.info(f"[pause-games] ({source}) pid {pid} was already unpaused on wake")

        # Primary: the game the frontend currently considers focused -
        # deliberately not last_paused_pid, since onSuspend's own "pause
        # everything" pass in backend.ts can pause several apps
        # concurrently and last_paused_pid would end up pointing at
        # whichever of those calls landed last, not reliably the active
        # game. focused_pid only ever comes from the one place in
        # backend.ts that identifies the actually-focused game.
        game_pid = await self._active_game_pid()
        if game_pid:
            await resume_if_paused(game_pid, "focused_pid")
        else:
            decky_plugin.logger.info("[pause-games] no focused_pid tracked")

        # Fallback: the game the streaming handler itself paused. Covers
        # e.g. suspending via SSH while Sunshine was still connected -
        # in that case CLIENT DISCONNECTED (not overlay-pause or
        # pause-before-suspend) is what paused the game, and
        # sunshine_paused_appid is the only record of that. Resolved and
        # resumed here too (resume_if_paused is a no-op if it's already
        # running, e.g. because it was the same app as focused_pid).
        if self.sunshine_paused_appid is not None:
            pid = await self.pid_from_appid(self.sunshine_paused_appid)
            await resume_if_paused(pid, "sunshine_paused_appid")
            self.sunshine_paused_appid = None

        # Grace period: give the sunshine journal watcher a chance to
        # catch up on any backlog before we stop suppressing streaming-triggered
        # auto-pause. Any CLIENT DISCONNECTED it processes in this window
        # is treated as a stale echo of the same suspend event, not a
        # genuine new disconnect. Scheduled as a task instead of awaited
        # inline so the dbus loop keeps reading PrepareForSleep events;
        # a new suspend bumps the generation and cancels this task, so a
        # stale timer can never clear the new suspend's flag.
        if self.resume_grace_task:
            self.resume_grace_task.cancel()
        self.resume_grace_task = asyncio.create_task(
            self._end_resume_grace(self.suspend_generation)
        )

    async def _end_resume_grace(self, generation: int):
        try:
            await asyncio.sleep(self.RESUME_GRACE_SECONDS)
        except asyncio.CancelledError:
            return
        if generation != self.suspend_generation:
            # A newer suspend took over while the grace was running.
            return
        self.system_suspending = False
        decky_plugin.logger.info("[pause-games] post-resume grace period over, system_suspending cleared")

    async def is_paused(self, pid: int) -> bool:
        try:
            clean_env = os.environ.copy()
            clean_env["LD_LIBRARY_PATH"] = ""
            with subprocess.Popen(["ps", "--ppid", str(pid), "-o", "stat="], stdout=subprocess.PIPE, env=clean_env) as p:
                return p.stdout.readline().lstrip().startswith(b'T')
        except:
            return False

    async def pause(self, pid: int) -> bool:
        caller = self._caller_label()
        pids = get_all_children(pid)
        if not pids:
            decky_plugin.logger.warning(
                f"[pause-games] pause({pid}) called from {caller}: no child "
                "processes found, nothing to stop"
            )
            return False
        command = ["kill", "-SIGSTOP"]
        command.extend(pids)
        try:
            clean_env = os.environ.copy()
            clean_env["LD_LIBRARY_PATH"] = ""
            ok = subprocess.run(command, stderr=sys.stderr, stdout=sys.stdout, env=clean_env).returncode == 0
            if ok:
                self.last_paused_pid = pid
                stopped = {int(p) for p in pids}
                self.stopped_pids.update(stopped)
                self.drift_reported.difference_update(stopped)
            decky_plugin.logger.info(
                f"[pause-games] pause({pid}) called from {caller}: "
                f"SIGSTOP {len(pids)} pids -> {'ok' if ok else 'failed'}"
            )
            return ok
        except Exception as e:
            decky_plugin.logger.error(
                f"[pause-games] pause({pid}) called from {caller} raised: {e}"
            )
            return False


    async def resume(self, pid: int) -> bool:
        caller = self._caller_label()
        pids = get_all_children(pid)
        if not pids:
            decky_plugin.logger.warning(
                f"[pause-games] resume({pid}) called from {caller}: no child "
                "processes found, nothing to continue"
            )
            return False
        command = ["kill", "-SIGCONT"]
        command.extend(pids)
        try:
            clean_env = os.environ.copy()
            clean_env["LD_LIBRARY_PATH"] = ""
            ok = subprocess.run(command, stderr=sys.stderr, stdout=sys.stdout, env=clean_env).returncode == 0
            if ok:
                resumed = {int(p) for p in pids}
                self.stopped_pids.difference_update(resumed)
                self.drift_reported.difference_update(resumed)
            decky_plugin.logger.info(
                f"[pause-games] resume({pid}) called from {caller}: "
                f"SIGCONT {len(pids)} pids -> {'ok' if ok else 'failed'}"
            )
            return ok
        except Exception as e:
            decky_plugin.logger.error(
                f"[pause-games] resume({pid}) called from {caller} raised: {e}"
            )
            return False

    async def terminate(self, pid: int) -> bool:
        pids = get_all_children(pid)
        if pids:
            command = ["kill", "-SIGTERM"]
            command.extend(pids)
            try:
                clean_env = os.environ.copy()
                clean_env["LD_LIBRARY_PATH"] = ""
                return subprocess.run(command, stderr=sys.stderr, stdout=sys.stdout, env=clean_env).returncode == 0
            except:
                return False
        else:
            return False

    async def kill(self, pid: int) -> bool:
        pids = get_all_children(pid)
        if pids:
            command = ["kill", "-SIGKILL"]
            command.extend(pids)
            try:
                clean_env = os.environ.copy()
                clean_env["LD_LIBRARY_PATH"] = ""
                return subprocess.run(command, stderr=sys.stderr, stdout=sys.stdout, env=clean_env).returncode == 0
            except:
                return False
        else:
            return False

    async def pid_from_appid(self, appid: int) -> int:
        # pgrep matches the *whole* argv string, and the modern Steam
        # runtime wraps the real reaper in several processes that embed
        # the reaper command line in their own argv
        # (steam-runtime-launch-client, steam-runtime-supervisor, sh -c).
        # An unanchored `/reaper\s.*AppId=N` pattern matched those wrappers
        # too, and --oldest then picked the outermost one - which has no
        # children of its own, so get_all_children() came back empty and
        # pause()/resume() silently returned False for every game.
        #
        # Anchor the pattern to processes whose own argv[0] is the reaper
        # binary, and keep a ps-based fallback for reaper builds where
        # argv[0] is not a path.
        #
        # Take the newest match (not the oldest): with SteamRT3 the game can
        # be started more than once (e.g. after a relaunch) and an older
        # stopped/leftover reaper may still match; the newest one owns the
        # live children. Matches upstream SDH-PauseGames 65d835d.
        clean_env = os.environ.copy()
        clean_env["LD_LIBRARY_PATH"] = ""
        pid = b""
        try:
            with subprocess.Popen(
                ["pgrep", "--full", "--newest",
                 rf"^([^ ]*/)?reaper\s.*\bAppId={appid}\b"],
                stdout=subprocess.PIPE,
                env=clean_env,
            ) as p:
                pid = p.stdout.read().strip()
        except Exception:
            pid = b""
        if pid:
            return int(pid)

        # Fallback: exact process name "reaper" whose command line carries
        # this AppId as a standalone argument.
        wanted = f"AppId={appid}"
        try:
            with subprocess.Popen(
                ["ps", "-eo", "pid=,comm=,args="],
                stdout=subprocess.PIPE,
                env=clean_env,
            ) as p:
                for line in p.stdout.read().decode(errors="ignore").splitlines():
                    parts = line.split(None, 2)
                    if len(parts) != 3 or parts[1] != "reaper":
                        continue
                    if wanted in parts[2].split():
                        return int(parts[0])
        except Exception:
            pass
        return 0

    async def appid_from_pid(self, pid: int) -> int:
        # search upwards for the process that has the AppId= command line argument
        while pid and pid != 1:
            try:
                args = []
                with open(f"/proc/{pid}/cmdline", "r") as f:
                    args = f.read().split('\0')
                for arg in args:
                    arg = arg.strip()
                    if arg.startswith("AppId="):
                        arg = arg.lstrip("AppId=")
                        if arg:
                            return int(arg)
            except:
                pass
            try:
                strppid = ""
                clean_env = os.environ.copy()
                clean_env["LD_LIBRARY_PATH"] = ""
                with subprocess.Popen(["ps", "--pid", str(pid), "-o", "ppid="], stdout=subprocess.PIPE, env=clean_env) as p:
                    strppid = p.stdout.read().strip()
                if strppid:
                    pid = int(strppid)
                else:
                    break
            except:
                break
        return 0

    async def load_settings(self) -> dict[str, Any]:
        return self.settings.settings

    async def set_focused_pid(self, pid: int, appid: int = 0) -> None:
        self.focused_pid = pid
        if appid:
            # Persist the appid so a plugin reload that happens while a
            # game is already focused (no focus-change event follows)
            # can still resolve the active game for streaming pause and
            # resume-on-wake.
            try:
                self.settings.setSetting("lastFocusedAppid", int(appid))
            except Exception:
                pass

    async def save_setting(self, key: str, value: Any) -> None:
        self.settings.setSetting(key, value)

    async def log_frontend(self, message: str) -> None:
        """Persist a frontend-side trace line into the backend plugin log.

        The frontend's console.log goes to the Steam UI console, which is
        not persisted; focus-change / resume decisions therefore leave no
        evidence in the plugin log. Everything the frontend wants us to
        see later comes through here.
        """
        try:
            text = str(message)[:500]
        except Exception:
            text = "<unprintable>"
        decky_plugin.logger.info(f"[pause-games][fe] {text}")

    async def add_no_auto_pause_set(self, appid: int) -> None:
        curr = set(self.settings.getSetting("noAutoPauseSet", []))
        curr.add(appid)
        self.settings.setSetting("noAutoPauseSet", list(curr))

    async def remove_no_auto_pause_set(self, appid: int) -> None:
        curr = set(self.settings.getSetting("noAutoPauseSet", []))
        curr.discard(appid)
        self.settings.setSetting("noAutoPauseSet", list(curr))
