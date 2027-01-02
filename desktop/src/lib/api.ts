import { invoke } from "@tauri-apps/api/core"
import { listen, type UnlistenFn } from "@tauri-apps/api/event"

export interface LogEntry {
  ts: string
  level: string
  message: string
}

export interface TaskStatePayload {
  running: boolean
  kind: string
  message: string
  exitCode: number | null
}

export interface AuthStatusDto {
  supported: boolean
  saved: boolean
  useCookies: boolean
  targetName: string
  maskedUsername: string
  profile: string
}

export interface BankStats {
  bank_dir: string
  exam_count: number
  quiz_by_id: number
  quiz_by_title: number
  video_count: number
  missing_count: number
}

export interface BankSearchHit {
  source: string
  key: string
  answer: string
}

export interface ConfigSummaryDto {
  jobs: number
  speed: number
  videoMode: string
  notopenAction: string
  retryInterval: number
  autoSequentialUnlock: boolean
  skipCompletedCourses: boolean
  autoSign: boolean
  checkExitIp: boolean
  addLearningCount: boolean
  targetCount: number
  examEnabled: boolean
  bankDir: string
  profile: string
  proxyUrl: string
  useEnvProxy: boolean
  useCookies: boolean
  courseList: string
}

export interface DashboardSnapshotDto {
  projectRoot: string
  configPath: string
  hasPythonBridge: boolean
  auth: AuthStatusDto
  bank: BankStats
  config: ConfigSummaryDto
  task: TaskStatePayload
  logs: LogEntry[]
}

export interface NetCheckDto {
  fakeIp: boolean
  nic: string | null
  nicMs: number
  bypassLan: string | null
  resolved: number
  totalHosts: number
  totalMs: number
}

export interface CourseStatusRowDto {
  courseId: string
  clazzId: string
  cpi: string
  title: string
  teacher: string
  done: number
  total: number
  percent: number
  statusCode: string
  statusZh: string
  description: string
}

export interface CourseStatusResultDto {
  courses: CourseStatusRowDto[]
  sumDone: number
  sumTotal: number
  exitCode: number
  elapsedMs: number
}

export interface BankSearchResultDto {
  totalHits: number
  hits: BankSearchHit[]
}

export interface BankMergeResultDto {
  addedExam: number
  addedQuiz: number
  addedVideo: number
  stats: BankStats
}

export interface StudyParams {
  courseList?: string
  speed?: number
  jobs?: number
  videoMode?: string
  mode?: string
  notopenAction?: string
  autoSign?: boolean
  runExamAfter?: boolean
  addLearningCount?: boolean
  targetCount?: number
  proxy?: string
}

export interface BridgeParams {
  action: string
  args: string[]
}

export function isTauriRuntime(): boolean {
  return typeof window !== "undefined" && "__TAURI_INTERNALS__" in window
}

export async function getAppState(): Promise<DashboardSnapshotDto> {
  return invoke<DashboardSnapshotDto>("get_app_state")
}

export async function runNetCheck(): Promise<NetCheckDto> {
  return invoke<NetCheckDto>("run_net_check")
}

export async function fetchCourseStatus(
  listFilter?: string
): Promise<CourseStatusResultDto> {
  return invoke<CourseStatusResultDto>("fetch_course_status", {
    listFilter: listFilter?.trim() ? listFilter.trim() : null,
  })
}

export async function startStudy(params: StudyParams): Promise<void> {
  return invoke<void>("start_study", { params })
}

export async function runPlanABridge(params: BridgeParams): Promise<void> {
  return invoke<void>("run_plan_a_bridge", { params })
}

export async function cancelActiveTask(): Promise<boolean> {
  return invoke<boolean>("cancel_active_task")
}

export async function bankGetStats(): Promise<BankStats> {
  return invoke<BankStats>("bank_get_stats")
}

export async function bankSearch(
  keyword: string,
  limit = 100
): Promise<BankSearchResultDto> {
  return invoke<BankSearchResultDto>("bank_search", { keyword, limit })
}

export async function bankMerge(
  sourcePath: string,
  overwrite: boolean
): Promise<BankMergeResultDto> {
  return invoke<BankMergeResultDto>("bank_merge", { sourcePath, overwrite })
}

export async function bankExport(): Promise<BankStats> {
  return invoke<BankStats>("bank_export")
}

export async function authGetStatus(): Promise<AuthStatusDto> {
  return invoke<AuthStatusDto>("auth_get_status")
}

export async function authSave(
  username: string,
  password: string
): Promise<AuthStatusDto> {
  return invoke<AuthStatusDto>("auth_save", { username, password })
}

export async function authClear(): Promise<AuthStatusDto> {
  return invoke<AuthStatusDto>("auth_clear")
}

export async function clearLogs(): Promise<void> {
  return invoke<void>("clear_logs")
}

export async function subscribeLogs(
  onEntry: (entry: LogEntry) => void
): Promise<UnlistenFn> {
  if (!isTauriRuntime()) {
    return () => {}
  }
  return listen<LogEntry>("cx-log", (event) => {
    onEntry(event.payload)
  })
}

export async function subscribeTaskState(
  onState: (payload: TaskStatePayload) => void
): Promise<UnlistenFn> {
  if (!isTauriRuntime()) {
    return () => {}
  }
  return listen<TaskStatePayload>("cx-task-state", (event) => {
    onState(event.payload)
  })
}
