import sys
import subprocess
import os
import re
import asyncio
import tempfile
import time
import threading
import collections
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
# Where Sunshine writes its own log file. It is tailed *alongside* the
# journal: journald rate-limits user@1000.service while Sunshine streams
# (its encoder emits hundreds of thousands of verbose lines per minute),
# silently dropping CLIENT DISCONNECTED / sink-restore lines from the
# journal but never from this file.
SUNSHINE_LOG_RELPATH = ".config/sunshine/sunshine.log"

# The only Sunshine log lines _handle_sunshine_event reacts to. Checked
# with plain substring tests so tailing the verbose log costs almost
# nothing per line.
SUNSHINE_EVENT_MARKERS = (
    "CLIENT CONNECTED",
    "CLIENT DISCONNECTED",
    "Setting default sink to:",
    "steam://rungameid/",
)


def is_sunshine_event_line(line: str) -> bool:
    return any(marker in line for marker in SUNSHINE_EVENT_MARKERS)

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
    # A journalctl that exits faster than this is treated as broken
    # rather than as "ran fine, reattach" - otherwise a journal that is
    # readable only by root makes the monitor loop spin on 1s restarts.
    JOURNAL_MIN_UPTIME_SECONDS = 5

    # Suspend/resume timing (kept as attributes so tests can shorten them).
    SUSPEND_SAFETY_SECONDS = 30
    RESUME_GRACE_SECONDS = 10

    # When on, a game frozen because the streaming session ended may only be
    # thawed manually (the pause/resume button in the plugin) or by the
    # stream reconnecting. Automatic paths - the frontend focus handler and
    # the wake-from-suspend handlers - must leave it alone. Read live on
    # every resume so toggling it takes effect without a plugin reload.
    STREAM_FREEZE_LOCK_SETTING = "streamFreezeManualResume"
    # Optional manual override for the Sunshine log file path. Empty means
    # auto-detect: watch both the Sunshine journal and the default log file.
    # When set, stream events are read from that file only.
    SUNSHINE_LOG_SETTING = "sunshineLogPath"

    def __init__(self):
        self.stream_monitor_task = None
        self.streaming_active = True
        self.sunshine_paused_appid = None
        # pid -> appid for every game WE froze because its stream ended.
        # This is what _stream_freeze_locked() consults: while the option is
        # on, resume() refuses to SIGCONT these trees unless the caller is
        # the manual resume path or a stream reconnect. Entries are dropped
        # on the first successful resume (manual, reconnect, or normal once
        # the option is disabled) and lazily pruned when the pid disappears.
        self.stream_frozen = {}
        # AppID Sunshine launched for this stream session, parsed from its
        # journal line "Executing: [steam steam://rungameid/N]". When the
        # client starts a game through Sunshine's app list, Steam never
        # fires a focus-change event for it (the stream owns the display),
        # so the frontend's focused_pid/lastFocusedAppid can stay stuck on
        # whatever was focused before - which made the disconnect pause
        # resolve to nothing. This is the most direct evidence of what the
        # current stream is showing.
        self.streamed_appid = 0
        # Session-end watchdog. Sunshine does not always log
        # "CLIENT DISCONNECTED": when the client ends the session through
        # some paths (e.g. quitting the stream / stopping the app from the
        # host side), Sunshine only logs that it restored the host's
        # default audio sink and runs the app's Undo Cmd - no disconnect
        # line at all. Track the virtual sink Sunshine installs while
        # streaming (sink-sunshine-*) and treat "default sink restored to
        # a non-sunshine sink" as the session's end, debounced by a few
        # seconds so a normal CLIENT DISCONNECTED can cancel it first.
        self.streaming_sink_active = False
        self.session_end_task = None
        # Recently handled Sunshine event lines. The line text carries
        # Sunshine's own timestamp ([...]: Info: CLIENT ...), so the same
        # physical log line arriving from both the journal and the log
        # file is identical and can be suppressed. Bounded so it never
        # grows; 256 covers far more than any realistic cross-source lag.
        self.recent_sunshine_lines = collections.deque(maxlen=256)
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
        # pid -> (thread, stop_event) for the optional segmented-freeze
        # keepers (see _segment_keeper_loop).
        self.segment_keepers = {}

    # Asyncio-compatible long-running code, executed in a task when the plugin is loaded
    async def _main(self):
        self.settings = SettingsManager(name="settings", settings_directory=decky_plugin.DECKY_PLUGIN_SETTINGS_DIR)
        self.settings.read()
        self.stream_monitor_task = asyncio.create_task(self.monitor_sunshine_stream_events())
        self.suspend_resume_task = asyncio.create_task(self.monitor_suspend_resume())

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
        if self.session_end_task:
            self.session_end_task.cancel()
        self._stop_all_segment_keepers()

    # Function called after `_unload` during uninstall, utilize this to clean up processes and other remnants of your
    # plugin that may remain on the system
    async def _uninstall(self):
        pass

    # Migrations that should be performed before entering `_main()`.
    async def _migration(self):
        pass

    # -------------------------------------------------------------------
    # Sunshine stream event monitoring (journal + log file)
    # -------------------------------------------------------------------
    # Two sources are followed at the same time:
    #
    #   1. the journal of the Sunshine user service:
    #        journalctl --user -u app-dev.lizardbyte.app.Sunshine.service \
    #                   -f -n 0 --no-pager -o cat
    #      journald handles rotation and Sunshine restarts and normally
    #      delivers events first.
    #
    #   2. Sunshine's own log file (~/.config/sunshine/sunshine.log),
    #      with inode/truncation detection in _tail_sunshine_log_once so a
    #      restart that recreates the file is handled.
    #
    # The file is not a mere fallback: journald rate-limits
    # user@1000.service once Sunshine's verbose encoder output starts
    # (measured: "Suppressed 138757 messages from user@1000.service" per
    # 30s window), which silently drops CLIENT DISCONNECTED and the
    # sink-restore lines from the journal. The log file keeps every line,
    # so tailing it guarantees the stream-end freeze still fires while
    # the journal is lossy. Both feeds go through _process_sunshine_line,
    # which drops a line already handled from the other source.
    # -------------------------------------------------------------------

    def _sunshine_default_log_path(self) -> str:
        return os.path.join(os.path.expanduser("~"), SUNSHINE_LOG_RELPATH)

    def _configured_sunshine_log_path(self) -> str:
        """Return the user's custom Sunshine log path, or "" for auto."""
        try:
            value = self.settings.getSetting(self.SUNSHINE_LOG_SETTING, "")
        except Exception:
            return ""
        if not isinstance(value, str):
            return ""
        value = value.strip()
        if not value:
            return ""
        return os.path.expanduser(value)

    async def resolve_sunshine_log_dir(self) -> str:
        """Directory the GUI file picker should open at for Sunshine logs."""
        path = self._configured_sunshine_log_path() or self._sunshine_default_log_path()
        if os.path.isdir(path):
            return path
        parent = os.path.dirname(path)
        while parent and not os.path.isdir(parent):
            next_parent = os.path.dirname(parent)
            if next_parent == parent:
                break
            parent = next_parent
        if parent and os.path.isdir(parent):
            return parent
        return os.path.expanduser("~")

    async def monitor_sunshine_stream_events(self):
        # Re-read the path setting every second so changing it in the
        # frontend takes effect without reloading the plugin. In auto mode
        # the journal and the default log file are watched together: the
        # journal normally delivers events first, but its rate limiting
        # (see SUNSHINE_EVENT_MARKERS' comment) can drop them, and the file
        # tail is the backstop that never loses a line. When a custom path
        # is configured, that file is the preferred source and is tailed
        # on its own.
        tasks: list[asyncio.Task] = []
        current_custom = None
        first_run = True
        try:
            while True:
                custom = self._configured_sunshine_log_path()
                if first_run or custom != current_custom:
                    for task in tasks:
                        task.cancel()
                    if tasks:
                        await asyncio.gather(*tasks, return_exceptions=True)
                    tasks = []
                    current_custom = custom
                    if custom:
                        decky_plugin.logger.info(
                            f"[pause-games] following custom sunshine log file {custom}"
                        )
                        tasks.append(asyncio.create_task(
                            self._monitor_sunshine_log_file(custom)
                        ))
                    else:
                        log_path = self._sunshine_default_log_path()
                        decky_plugin.logger.info(
                            "[pause-games] following sunshine journal and "
                            f"default log file {log_path}"
                        )
                        tasks.append(asyncio.create_task(
                            self._monitor_sunshine_journal(log_path)
                        ))
                        tasks.append(asyncio.create_task(
                            self._monitor_sunshine_log_file(log_path)
                        ))
                    first_run = False
                await asyncio.sleep(1)
        finally:
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)

    async def _monitor_sunshine_journal(self, log_path: str):
        # Consecutive journal attach failures. journalctl can exit right
        # after starting (unreadable user journal, rate limiting on the
        # user manager, ...). Retrying it in a tight 1s loop would spin
        # forever and flood the log, so back off the journal probe. The
        # log tailer runs in its own task regardless, so stream events
        # are still covered while the journal is unusable.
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
                    f"relying on {log_path} until it recovers"
                )
            elif failures % 10 == 0:
                decky_plugin.logger.warning(
                    "[pause-games] still without a usable sunshine journal "
                    f"after {failures} attempts"
                )

            # 2s, 4s, 8s ... capped at 60s. Later retries stop a
            # repeatedly-dying journalctl from burning CPU.
            backoff = 2 if failures == 1 else min(2 ** min(failures, 6), 60)
            await asyncio.sleep(backoff)

    async def _monitor_sunshine_log_file(self, log_path: str):
        # Sunshine's own log file, tailed continuously and independently
        # of the journal. This is the safety net for journald dropping
        # lines under rate limiting: the plugin's stream-end freeze
        # must not depend on a verbose encoder flood not happening.
        while True:
            try:
                await self._tail_sunshine_log_once(log_path)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                decky_plugin.logger.error(
                    f"[pause-games] log monitor error: {e}"
                )
                await asyncio.sleep(2)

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
                        line = raw_line.decode(errors="ignore")
                        if is_sunshine_event_line(line):
                            await self._process_sunshine_line(line)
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
                    if is_sunshine_event_line(line):
                        await self._process_sunshine_line(line)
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
        if self.focused_pid and os.path.exists(f"/proc/{self.focused_pid}"):
            return self.focused_pid
        appid = 0
        try:
            appid = int(self.settings.getSetting("lastFocusedAppid", 0) or 0)
        except (TypeError, ValueError):
            appid = 0
        if not appid:
            return 0
        return await self.pid_from_appid(appid)

    async def _running_game_candidates(self) -> list[tuple[int, int]]:
        """(appid, reaper pid) for every currently running Steam game."""
        seen: dict[int, int] = {}
        try:
            with subprocess.Popen(
                ["ps", "-eo", "pid=,comm=,args="],
                stdout=subprocess.PIPE,
            ) as p:
                for line in p.stdout.read().decode(errors="ignore").splitlines():
                    parts = line.split(None, 2)
                    if len(parts) != 3 or parts[1] != "reaper":
                        continue
                    match = re.search(r"\bAppId=(\d+)\b", parts[2])
                    if match:
                        seen[int(match.group(1))] = int(parts[0])
        except Exception as e:
            decky_plugin.logger.warning(
                f"[pause-games] could not scan running games: {e}"
            )
        return list(seen.items())

    async def _resolve_stream_game_pid(self) -> int:
        """Resolve the game the current stream session is showing.

        Order of evidence:
        1. the appid Sunshine launched for this session (most accurate when
           the client started the game from Sunshine's app list - Steam
           does not report that game as focused in that case),
        2. the frontend's focused game, if its process still exists,
        3. the last appid the frontend reported before focus was lost,
        4. the running game with the largest process tree (normal case on
           a Game Mode host: exactly one game is running).
        """
        if self.streamed_appid:
            pid = await self.pid_from_appid(self.streamed_appid)
            if pid:
                decky_plugin.logger.info(
                    f"[pause-games] using appid {self.streamed_appid} launched by sunshine"
                )
                return pid

        if self.focused_pid and os.path.exists(f"/proc/{self.focused_pid}"):
            if get_all_children(self.focused_pid):
                decky_plugin.logger.info(
                    f"[pause-games] using frontend focused pid {self.focused_pid}"
                )
                return self.focused_pid

        appid = 0
        try:
            appid = int(self.settings.getSetting("lastFocusedAppid", 0) or 0)
        except (TypeError, ValueError):
            appid = 0
        if appid:
            pid = await self.pid_from_appid(appid)
            if pid:
                decky_plugin.logger.info(
                    f"[pause-games] using lastFocusedAppid {appid} (pid {pid})"
                )
                return pid

        best_appid, best_pid, best_children = 0, 0, 0
        for cand_appid, cand_pid in await self._running_game_candidates():
            children = len(get_all_children(cand_pid))
            if children > best_children:
                best_appid, best_pid, best_children = cand_appid, cand_pid, children
        if best_pid:
            decky_plugin.logger.info(
                f"[pause-games] falling back to running appid {best_appid} "
                f"(pid {best_pid}, {best_children} processes)"
            )
        return best_pid

    async def _process_sunshine_line(self, line: str):
        """Handle an event line from either source, once."""
        key = line.strip()
        if key in self.recent_sunshine_lines:
            return
        self.recent_sunshine_lines.append(key)
        await self._handle_sunshine_event(line)

    async def _handle_sunshine_event(self, line: str):
        # Remember which app Sunshine itself launched for this session -
        # this is the game the stream is showing, even when Steam never
        # reports it as focused (typical when the client starts the game
        # from Sunshine's app list).
        rungame = re.search(r"steam://rungameid/(\d+)", line)
        if rungame:
            self.streamed_appid = int(rungame.group(1))
            decky_plugin.logger.info(
                f"[pause-games] sunshine launched appid {self.streamed_appid}; "
                f"will pause it on disconnect"
            )

        # Track the session's audio sink lifecycle. Sunshine installs a
        # sink-sunshine-* virtual sink while streaming and restores the
        # host's default sink when the session ends. Not every way of
        # ending a session logs "CLIENT DISCONNECTED" (quitting the stream
        # from the host side, for example, only logs the sink restore and
        # the app's Undo Cmd), but the sink restore is always logged - see
        # _session_end_after_grace().
        sink = re.search(r"Setting default sink to: \[([^\]]+)\]", line)
        if sink:
            sink_name = sink.group(1)
            if "sunshine" in sink_name:
                self.streaming_sink_active = True
            elif self.streaming_sink_active and self.streaming_active:
                self.streaming_sink_active = False
                self._schedule_session_end_watchdog()

        # ---------------------------------------------------------------
        # CLIENT CONNECTED (Streaming Resumed)
        # ---------------------------------------------------------------
        if "CLIENT CONNECTED" in line:
            self.streaming_active = True
            self.streaming_sink_active = False
            self._cancel_session_end_watchdog()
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
                paused_appid = self.sunshine_paused_appid
                game_pid = await self.pid_from_appid(paused_appid)
                if game_pid != 0:
                    disabled_games = set(self.settings.getSetting("noAutoPauseSet", []))

                    if paused_appid not in disabled_games:
                        if await self.is_paused(game_pid):
                            decky_plugin.logger.info(
                                f"[pause-games] CLIENT CONNECTED: resuming pid {game_pid} "
                                f"(appid {paused_appid}) that we paused on disconnect"
                            )
                            # force=True: reconnecting the stream is one of
                            # the two allowed ways to lift a stream-end
                            # freeze (STREAM_FREEZE_LOCK_SETTING).
                            await self.resume(game_pid, force=True)

                # Reconnecting lifts the freeze even when the game had
                # already exited and there was nothing left to thaw.
                self._clear_stream_frozen_appid(paused_appid)
                self.sunshine_paused_appid = None

        # ---------------------------------------------------------------
        # CLIENT DISCONNECTED (Streaming Ended)
        # ---------------------------------------------------------------
        elif "CLIENT DISCONNECTED" in line:
            self.streaming_active = False
            self._cancel_session_end_watchdog()
            decky_plugin.logger.info("[pause-games] sunshine CLIENT DISCONNECTED")
            await self._handle_stream_end("CLIENT DISCONNECTED")

    def _schedule_session_end_watchdog(self):
        self._cancel_session_end_watchdog()
        self.session_end_task = asyncio.create_task(self._session_end_after_grace())

    def _cancel_session_end_watchdog(self):
        task = self.session_end_task
        self.session_end_task = None
        if task and not task.done():
            task.cancel()

    async def _session_end_after_grace(self):
        try:
            await asyncio.sleep(3)
        except asyncio.CancelledError:
            return
        if not self.streaming_active:
            return
        self.streaming_active = False
        decky_plugin.logger.info(
            "[pause-games] stream session ended without CLIENT DISCONNECTED "
            "(Sunshine restored the default audio sink); treating it as a disconnect"
        )
        await self._handle_stream_end("session ended without CLIENT DISCONNECTED")

    async def _handle_stream_end(self, trigger: str):
        """Pause the stream's game when the streaming session ends.

        Shared by the normal CLIENT DISCONNECTED path and the sink-based
        watchdog, so both behave identically (autoPause, noAutoPauseSet and
        suspend suppression all apply).
        """
        # A suspend commonly drops the stream too. If one is in progress
        # (or we're still in the post-resume grace period), the built-in
        # overlay-pause / pause-before-suspend mechanisms already own
        # pausing for this transition - don't also pause here, or the two
        # can race/fight each other.
        if self.system_suspending:
            decky_plugin.logger.info(
                f"[pause-games] {trigger} suppressed: system_suspending is True"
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

        # Pause the game the current stream is showing. Prefer the appid
        # Sunshine launched for this session, then the frontend's focus
        # tracking, then a running-game scan - see
        # _resolve_stream_game_pid().
        game_pid = await self._resolve_stream_game_pid()
        if not game_pid:
            decky_plugin.logger.warning(
                f"[pause-games] {trigger}: could not resolve a running "
                f"game (streamed_appid={self.streamed_appid}, "
                f"focused_pid={self.focused_pid}, "
                f"lastFocusedAppid={self.settings.getSetting('lastFocusedAppid', 0)}) "
                f"- nothing paused"
            )
        if game_pid and not await self.is_paused(game_pid):
            game_appid = await self.appid_from_pid(game_pid)
            disabled_games = set(self.settings.getSetting("noAutoPauseSet", []))

            if game_appid not in disabled_games:
                if await self.pause(game_pid):
                    decky_plugin.logger.info(
                        f"[pause-games] {trigger}: paused pid {game_pid} (appid {game_appid})"
                    )
                    # appid 0 means "could not resolve" - don't store
                    # a bogus 0 for the resume-on-connect path.
                    self.sunshine_paused_appid = game_appid or None
                    # Remember exactly which process tree this freeze
                    # belongs to, so the optional "manual/reconnect only"
                    # lock can tell it apart from games paused by focus
                    # changes or by the user (see resume()).
                    self.stream_frozen[game_pid] = game_appid or 0

    # -------------------------------------------------------------------
    # Stream-end freeze lock (manual resume / reconnect only)
    # -------------------------------------------------------------------
    def _stream_freeze_lock_enabled(self) -> bool:
        """Whether stream-end freezes may only be lifted manually/on reconnect."""
        try:
            enabled = self.settings.getSetting(self.STREAM_FREEZE_LOCK_SETTING, False)
        except Exception:
            return False
        if isinstance(enabled, str):
            return enabled.strip().lower() in ("true", "1", "yes", "on")
        return bool(enabled)

    def _is_stream_frozen_pid(self, pid: int) -> bool:
        """True when pid still belongs to a game frozen by a stream end.

        Runs a liveness check first: a record whose process is gone is
        stale and must never block a later game that happens to reuse the
        pid.
        """
        if not pid or pid not in self.stream_frozen:
            return False
        if not os.path.exists(f"/proc/{pid}"):
            self.stream_frozen.pop(pid, None)
            return False
        return True

    def _stream_freeze_locked(self, pid: int) -> bool:
        return self._stream_freeze_lock_enabled() and self._is_stream_frozen_pid(pid)

    def _clear_stream_frozen_appid(self, appid: int) -> None:
        for frozen_pid, frozen_appid in list(self.stream_frozen.items()):
            if frozen_appid == appid:
                self.stream_frozen.pop(frozen_pid, None)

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

        async def resume_if_paused(pid: int, source: str) -> bool:
            """Resume pid on wake unless it is deliberately kept frozen.

            Returns False when the game is a stream-end freeze the user
            asked to keep (STREAM_FREEZE_LOCK_SETTING), True otherwise -
            including when there was nothing to resume.
            """
            if not pid:
                return True
            appid = await self.appid_from_pid(pid)
            if appid in disabled_games:
                decky_plugin.logger.info(
                    f"[pause-games] ({source}) pid {pid} (appid {appid}) is in noAutoPauseSet, skipping resume"
                )
                return True
            if self._stream_freeze_locked(pid):
                # Wake-from-suspend is an automatic path. A game frozen by
                # a stream disconnect may only be thawed by the manual
                # button or by the stream reconnecting.
                decky_plugin.logger.info(
                    f"[pause-games] ({source}) pid {pid} (appid {appid}) stays frozen on wake: "
                    f"paused by a stream disconnect and {self.STREAM_FREEZE_LOCK_SETTING} is on"
                )
                return False
            if await self.is_paused(pid):
                decky_plugin.logger.info(f"[pause-games] ({source}) resuming pid {pid} (appid {appid}) on wake")
                await self.resume(pid)
            else:
                decky_plugin.logger.info(f"[pause-games] ({source}) pid {pid} was already unpaused on wake")
            return True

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
        # Keep the record when the freeze is locked: the stream may still
        # reconnect, and that reconnect is allowed to lift the freeze.
        if self.sunshine_paused_appid is not None:
            pid = await self.pid_from_appid(self.sunshine_paused_appid)
            if await resume_if_paused(pid, "sunshine_paused_appid"):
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

    # -------------------------------------------------------------------
    # Segmented freezing (optional mitigation for very long freezes)
    # -------------------------------------------------------------------
    # A multi-hour SIGSTOP starves the frozen process' PulseAudio connection:
    # the server keeps queueing requests that the frozen client cannot drain,
    # and when the client finally runs it tears down a pstream full of queued
    # memblocks - which is where libpulse 17.0 trips the pool accounting
    # assertion in pa_memblock_unref (pulsecore/memblock.c:236 stat_remove).
    # Observed with Silver Pines after a 110 minute freeze; freezes of 16
    # minutes or less never reproduced it. This option periodically thaws the
    # tree for a few seconds so that queue drains, then re-freezes it.
    SEGMENT_MIN_INTERVAL_SECONDS = 60
    SEGMENT_MIN_THAW_SECONDS = 1.0
    SEGMENT_MAX_THAW_SECONDS = 30.0

    def _segmented_freeze_config(self) -> tuple[float, float] | None:
        """Return (interval_seconds, thaw_seconds) or None when disabled."""
        try:
            enabled = self.settings.getSetting("segmentedFreeze", False)
            if isinstance(enabled, str):
                enabled = enabled.strip().lower() in ("true", "1", "yes", "on")
            if not enabled:
                return None
            interval = float(self.settings.getSetting("segmentIntervalMin", 20)) * 60.0
            thaw = float(self.settings.getSetting("segmentThawSec", 4))
        except Exception:
            return None
        interval = max(float(self.SEGMENT_MIN_INTERVAL_SECONDS), interval)
        thaw = max(self.SEGMENT_MIN_THAW_SECONDS, min(self.SEGMENT_MAX_THAW_SECONDS, thaw))
        return interval, thaw

    def _signal_pids(self, sig: str, pids: list[str]) -> bool:
        if not pids:
            return False
        try:
            clean_env = os.environ.copy()
            clean_env["LD_LIBRARY_PATH"] = ""
            command = ["kill", f"-{sig}"]
            command.extend(pids)
            return subprocess.run(
                command, stderr=sys.stderr, stdout=sys.stdout, env=clean_env
            ).returncode == 0
        except Exception:
            return False

    def _segment_keeper_loop(self, pid: int, stop: threading.Event, interval: float, thaw: float) -> None:
        decky_plugin.logger.info(
            "[pause-games] segmented freeze armed for pid %s (thaw %.1fs every %.0f min)"
            % (pid, thaw, interval / 60.0)
        )
        while True:
            if stop.wait(interval):
                return
            # Re-read the settings from disk once per cycle: this is an
            # experimental knob, so a user editing settings.json (or the
            # frontend changing the interval) should take effect without
            # having to reload the whole plugin.
            try:
                self.settings.read()
                config = self._segmented_freeze_config()
                if config:
                    interval, thaw = config
            except Exception:
                pass
            if self.system_suspending:
                # System suspend is in flight: nothing can run, skip the thaw.
                continue
            children = get_all_children(pid)
            if not children:
                decky_plugin.logger.info(
                    "[pause-games] segmented freeze: pid %s tree is gone, keeper stops" % pid
                )
                return
            thaw_started = time.time()
            if not self._signal_pids("SIGCONT", children):
                decky_plugin.logger.warning(
                    "[pause-games] segmented freeze: SIGCONT failed for pid %s" % pid
                )
                return
            decky_plugin.logger.info(
                "[pause-games] segmented freeze: thawed %d processes (pid %s)"
                % (len(children), pid)
            )
            if stop.wait(thaw) or stop.is_set():
                # A real resume (or unload) took over during the thaw; resume()
                # sends its own SIGCONT, so just leave the tree running.
                decky_plugin.logger.info(
                    "[pause-games] segmented freeze: resume during thaw, keeper exits (pid %s)" % pid
                )
                return
            children = get_all_children(pid)
            if not children:
                decky_plugin.logger.info(
                    "[pause-games] segmented freeze: pid %s tree gone after thaw" % pid
                )
                return
            if not self._signal_pids("SIGSTOP", children):
                decky_plugin.logger.warning(
                    "[pause-games] segmented freeze: SIGSTOP failed for pid %s" % pid
                )
                return
            decky_plugin.logger.info(
                "[pause-games] segmented freeze: re-froze %d processes after %.1fs thaw (pid %s)"
                % (len(children), time.time() - thaw_started, pid)
            )

    def _start_segment_keeper(self, pid: int) -> None:
        if self.system_suspending:
            return
        config = self._segmented_freeze_config()
        if config is None:
            return
        existing = self.segment_keepers.get(pid)
        if existing and existing[0].is_alive():
            return
        stop = threading.Event()
        thread = threading.Thread(
            target=self._segment_keeper_loop,
            args=(pid, stop, config[0], config[1]),
            name="moonpause-segment-%s" % pid,
            daemon=True,
        )
        self.segment_keepers[pid] = (thread, stop)
        thread.start()

    def _stop_segment_keeper(self, pid: int) -> None:
        entry = self.segment_keepers.pop(pid, None)
        if not entry:
            return
        thread, stop = entry
        stop.set()
        thread.join(timeout=2.0)

    def _stop_all_segment_keepers(self) -> None:
        for pid in list(self.segment_keepers.keys()):
            self._stop_segment_keeper(pid)

    async def pause(self, pid: int) -> bool:
        pids = get_all_children(pid)
        if pids and self._signal_pids("SIGSTOP", pids):
            self.last_paused_pid = pid
            self._start_segment_keeper(pid)
            return True
        return False


    async def resume(self, pid: int, force: bool = False) -> bool:
        # Single choke point for every auto-resume path (frontend focus
        # handler, resume-on-wake, sink session watchdog). When the option
        # is on, a tree we froze because its stream ended stays stopped
        # until the user resumes it manually (force_resume) or reconnects
        # the stream (CLIENT CONNECTED passes force=True).
        if not force and self._stream_freeze_locked(pid):
            decky_plugin.logger.info(
                "[pause-games] refusing to resume pid %s: it was frozen by a "
                "stream disconnect and %s is on (resume it manually or "
                "reconnect the stream)" % (pid, self.STREAM_FREEZE_LOCK_SETTING)
            )
            return False
        # Stop the keeper first: it must not re-freeze the tree after this
        # resume's SIGCONT.
        self._stop_segment_keeper(pid)
        pids = get_all_children(pid)
        if pids:
            if self._signal_pids("SIGCONT", pids):
                # A successful resume ends the stream-freeze episode: drop
                # the record so a later unrelated pause of the same game is
                # handled normally again (and so the resume-on-connect
                # bookkeeping does not fire for an already running game).
                appid = self.stream_frozen.pop(pid, None)
                if appid is not None and self.sunshine_paused_appid == appid:
                    self.sunshine_paused_appid = None
                return True
        return False

    async def force_resume(self, pid: int) -> bool:
        """Resume a game even when it is a locked stream-end freeze.

        Used by the plugin's manual pause/resume button - the user
        explicitly asking for this game to run is one of the two ways a
        stream-end freeze may be lifted.
        """
        return await self.resume(pid, force=True)

    async def terminate(self, pid: int) -> bool:
        self._stop_segment_keeper(pid)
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
        self._stop_segment_keeper(pid)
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

    async def add_no_auto_pause_set(self, appid: int) -> None:
        curr = set(self.settings.getSetting("noAutoPauseSet", []))
        curr.add(appid)
        self.settings.setSetting("noAutoPauseSet", list(curr))

    async def remove_no_auto_pause_set(self, appid: int) -> None:
        curr = set(self.settings.getSetting("noAutoPauseSet", []))
        curr.discard(appid)
        self.settings.setSetting("noAutoPauseSet", list(curr))
