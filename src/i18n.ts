export type Language = "en" | "zh";

export const LANGUAGES: { data: Language; label: string }[] = [
  { data: "en", label: "English" },
  { data: "zh", label: "简体中文" },
];

export interface Strings {
  language: string;
  pauseBeforeSuspend: string;
  pauseBeforeSuspendTooltip: string;
  pauseOnFocusLoss: string;
  pauseOnFocusLossTooltip: string;
  alsoOnOverlay: string;
  alsoOnOverlayTooltip: string;
  unfreezeManual: string;
  unfreezeManualTooltip: string;
  segmentedFreeze: string;
  segmentedFreezeTooltip: string;
  thawEvery: string;
  thawEverySuffix: string;
  thawFor: string;
  thawForSuffix: string;
  sunshineLogFile: string;
  sunshineCustomActive: (path: string) => string;
  sunshineAutoDetected: (path: string) => string;
  sunshinePickPlaceholder: string;
  set: string;
  reset: string;
  helpPauseBeforeSuspend: string;
  helpPauseBeforeSuspendLine1: string;
  helpPauseBeforeSuspendLine2: string;
  helpPauseOnFocus: string;
  helpPauseOnFocusLine1: string;
  helpPauseOnFocusLine2: string;
  helpAlsoOnOverlay: string;
  helpAlsoOnOverlayLine: string;
  helpAppsAppear: string;
  helpManualToggle: string;
}

export const STRINGS: Record<Language, Strings> = {
  en: {
    language: "Language",
    pauseBeforeSuspend: "Pause before Suspend",
    pauseBeforeSuspendTooltip:
      "Pause all apps before suspend and resume those not explicitely paused.",
    pauseOnFocusLoss: "Pause on focus/streaming loss",
    pauseOnFocusLossTooltip:
      "Pauses apps not in focus when switching between them or when moonlight connection is lost",
    alsoOnOverlay: "  ↳ Also on overlay",
    alsoOnOverlayTooltip: "Pause apps when interacting with Steam Overlay.",
    unfreezeManual: "  ↳ Unfreeze only manually/on reconnect",
    unfreezeManualTooltip:
      "A game paused because the Moonlight stream ended stays frozen until you resume it from the app list above or reconnect the stream. Focus changes and wake-from-suspend will not thaw it.",
    segmentedFreeze: "  ↳ Segmented freeze (experimental)",
    segmentedFreezeTooltip:
      "Thaws a paused game for a few seconds every N minutes and freezes it again, so the audio connection queue does not pile up. Works around a libpulse crash that only happens after very long freezes (2h+).",
    thawEvery: "   Thaw every",
    thawEverySuffix: "min",
    thawFor: "   Thaw for",
    thawForSuffix: "s",
    sunshineLogFile: "  ↳ Sunshine log file (optional)",
    sunshineCustomActive: (path) => `Custom path active: ${path}`,
    sunshineAutoDetected: (path) =>
      `Auto-detected (journal + ${path}). Click the box to choose a file, then press Set.`,
    sunshinePickPlaceholder: "Click to choose a Sunshine log file...",
    set: "Set",
    reset: "Reset",
    helpPauseBeforeSuspend: "- Pause before Suspend",
    helpPauseBeforeSuspendLine1: "Pauses all apps before system suspend.",
    helpPauseBeforeSuspendLine2: "May fix audio issues.",
    helpPauseOnFocus: "- Pause on focus/streaming loss",
    helpPauseOnFocusLine1:
      "Automatically pauses apps not in focus or when moonlight connection is lost. Manually setting the state of an app in this mode will sticky them",
    helpPauseOnFocusLine2: "until they are manually changed back.",
    helpAlsoOnOverlay: "- Also on overlay",
    helpAlsoOnOverlayLine:
      "Additionally pauses apps while interacting with the Steam Overlay.",
    helpAppsAppear: "Applications will appear here.",
    helpManualToggle: "To manually pause/resume the apps, press the apps icon.",
  },
  zh: {
    language: "语言",
    pauseBeforeSuspend: "挂起前暂停",
    pauseBeforeSuspendTooltip:
      "在系统挂起前暂停所有应用，并恢复那些未被手动暂停的应用。",
    pauseOnFocusLoss: "失去焦点或串流中断时暂停",
    pauseOnFocusLossTooltip:
      "当切换应用导致失去焦点，或 Moonlight 串流连接断开时暂停应用",
    alsoOnOverlay: "  ↳ 同时响应 Steam 叠加界面",
    alsoOnOverlayTooltip: "与 Steam 叠加界面交互时也暂停应用。",
    unfreezeManual: "  ↳ 仅在手动恢复或重新连接时解冻",
    unfreezeManualTooltip:
      "因 Moonlight 串流结束而被暂停的游戏会保持冻结，直到你在上方应用列表手动恢复它或重新连接串流。切换焦点和从挂起唤醒不会解冻它。",
    segmentedFreeze: "  ↳ 分段冻结（实验性）",
    segmentedFreezeTooltip:
      "每隔 N 分钟将已暂停的游戏解冻几秒后再冻结，避免音频连接队列堆积。可绕过长时间冻结（2 小时以上）后出现的 libpulse 崩溃。",
    thawEvery: "   解冻间隔",
    thawEverySuffix: "分钟",
    thawFor: "   解冻时长",
    thawForSuffix: "秒",
    sunshineLogFile: "  ↳ Sunshine 日志文件（可选）",
    sunshineCustomActive: (path) => `当前使用自定义路径：${path}`,
    sunshineAutoDetected: (path) =>
      `自动检测（journal + ${path}）。点击下方地址框选择文件，然后按“应用”。`,
    sunshinePickPlaceholder: "点击选择 Sunshine 日志文件...",
    set: "应用",
    reset: "重置",
    helpPauseBeforeSuspend: "- 挂起前暂停",
    helpPauseBeforeSuspendLine1: "在系统挂起前暂停所有应用。",
    helpPauseBeforeSuspendLine2: "可能修复音频问题。",
    helpPauseOnFocus: "- 失去焦点或串流中断时暂停",
    helpPauseOnFocusLine1:
      "当应用失去焦点或 Moonlight 连接断开时自动暂停应用。在此模式下手动设置应用状态会将其固定",
    helpPauseOnFocusLine2: "直到你手动改回。",
    helpAlsoOnOverlay: "- 同时响应 Steam 叠加界面",
    helpAlsoOnOverlayLine: "与 Steam 叠加界面交互时也会暂停应用。",
    helpAppsAppear: "应用将显示在这里。",
    helpManualToggle: "要手动暂停或恢复应用，请点击应用图标。",
  },
};

export function normalizeLanguage(value: unknown): Language {
  return value === "zh" ? "zh" : "en";
}
