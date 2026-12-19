import { callable } from "@decky/api"

export const is_paused = callable<[pid: number], boolean>("is_paused");
export const pause = callable<[pid: number], boolean>("pause");
export const resume = callable<[pid: number], boolean>("resume");
// Like resume(), but also lifts a "stream ended" freeze when the
// streamFreezeManualResume option is on. Only the manual pause/resume
// button should use this.
export const force_resume = callable<[pid: number], boolean>("force_resume");
// export const terminate = callable<[pid: number], boolean>("terminate");
// export const kill = callable<[pid: number], boolean>("kill");
export const pid_from_appid = callable<[appid: number], number>("pid_from_appid");
export const appid_from_pid = callable<[pid: number], number>("appid_from_pid");
export const set_focused_pid = callable<[pid: number, appid: number], void>("set_focused_pid");
export const load_settings = callable<[], any>("load_settings");
export const save_setting = callable<[key: string, value: any], void>("save_setting");
export const resolve_sunshine_log_dir = callable<[], string>("resolve_sunshine_log_dir");
export const add_no_auto_pause_set = callable<[appid: number], void>("add_no_auto_pause_set");
export const remove_no_auto_pause_set = callable<[appid: number], void>("remove_no_auto_pause_set");
