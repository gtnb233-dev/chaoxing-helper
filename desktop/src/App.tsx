import { lazy, Suspense, useCallback, useEffect, useMemo, useRef, useState } from "react"
import { coursePercent, isComplete } from "@/lib/progress"
import { useTheme } from "next-themes"
import {
  BookOpen,
  Database,
  GraduationCap,
  LayoutDashboard,
  Network,
  PlayCircle,
  Plus,
  RefreshCw,
  Settings,
  type LucideIcon,
} from "lucide-react"
import { toast } from "sonner"
import { Button } from "@/components/ui/button"
import { Separator } from "@/components/ui/separator"
import {
  Sheet,
  SheetContent,
  SheetDescription,
  SheetHeader,
  SheetTitle,
} from "@/components/ui/sheet"
import { Skeleton } from "@/components/ui/skeleton"
import { CommandPalette, type PaletteNavId } from "@/components/CommandPalette"
import { LogConsole } from "@/components/LogConsole"
import { OverviewView } from "@/components/OverviewView"
import { WindowTitleBar } from "@/components/WindowTitleBar"
import { cn } from "@/lib/utils"
import {
  cancelActiveTask,
  clearLogs,
  fetchCourseStatus,
  getAppState,
  isTauriRuntime,
  runNetCheck,
  runPlanABridge,
  startStudy,
  subscribeLogs,
  subscribeTaskState,
  type AuthStatusDto,
  type BankStats,
  type BridgeParams,
  type CourseStatusResultDto,
  type DashboardSnapshotDto,
  type LogEntry,
  type NetCheckDto,
  type StudyParams,
  type TaskStatePayload,
} from "@/lib/api"

const BankView = lazy(() =>
  import("@/components/BankView").then((m) => ({ default: m.BankView }))
)
const ExamView = lazy(() =>
  import("@/components/ExamView").then((m) => ({ default: m.ExamView }))
)
const SettingsView = lazy(() =>
  import("@/components/SettingsView").then((m) => ({ default: m.SettingsView }))
)
const StudyView = lazy(() =>
  import("@/components/StudyView").then((m) => ({ default: m.StudyView }))
)

function ViewLoading() {
  return (
    <div className="flex flex-col gap-4" role="status" aria-label="正在加载页面">
      <Skeleton className="h-8 w-52" />
      <Skeleton className="h-28 w-full" />
      <Skeleton className="h-64 w-full" />
    </div>
  )
}

type NavId = PaletteNavId

interface NavItem {
  id: NavId
  label: string
  icon: LucideIcon
}

const PRIMARY_NAV_ITEMS: NavItem[] = [
  { id: "overview", label: "学习总览", icon: LayoutDashboard },
  { id: "study", label: "自动学习", icon: PlayCircle },
  { id: "bank", label: "本地题库", icon: Database },
  { id: "exam", label: "在线考试", icon: GraduationCap },
]

const NAV_LABELS: Record<NavId, string> = {
  overview: "学习总览",
  study: "自动学习",
  bank: "本地题库",
  exam: "在线考试",
  settings: "凭据与直连",
}

const IDLE_TASK: TaskStatePayload = {
  running: false,
  kind: "idle",
  message: "内核空闲就绪",
  exitCode: null,
}

export default function App() {
  const { theme, setTheme } = useTheme()

  // 导航历史栈（支撑顶栏 ← / →）
  const [history, setHistory] = useState<NavId[]>(["overview"])
  const [historyIndex, setHistoryIndex] = useState(0)
  const activeNav = history[historyIndex] ?? "overview"

  // 壳层状态：桌面侧栏折叠 / 窄屏抽屉 / 日志抽屉 / Ctrl+K 搜索浮层
  const [sidebarOpen, setSidebarOpen] = useState(true)
  const [mobileNavOpen, setMobileNavOpen] = useState(false)
  const [logSheetOpen, setLogSheetOpen] = useState(false)
  const [paletteOpen, setPaletteOpen] = useState(false)

  // 侧栏单选激活课程捷径标识（保证全侧栏任意时刻严格仅高亮 1 项）
  const [activeShortcutCourseId, setActiveShortcutCourseId] = useState<string | null>(null)

  const [snapshot, setSnapshot] = useState<DashboardSnapshotDto | null>(null)
  const [loadingSnapshot, setLoadingSnapshot] = useState(true)
  const [courseStatus, setCourseStatus] = useState<CourseStatusResultDto | null>(null)
  const [loadingStatus, setLoadingStatus] = useState(false)
  const [syncedAt, setSyncedAt] = useState<string | null>(null)
  const [syncError, setSyncError] = useState<string | null>(null)
  const [netCheck, setNetCheck] = useState<NetCheckDto | null>(null)
  const [checkingNet, setCheckingNet] = useState(false)

  const [logs, setLogs] = useState<LogEntry[]>([])
  const [task, setTask] = useState<TaskStatePayload>(IDLE_TASK)
  const [prefillCourseId, setPrefillCourseId] = useState<string | null>(null)

  // Reject late results even when two accounts have the same masked display name.
  const authEpoch = useRef(0)
  const [accountView, setAccountView] = useState(0)
  const canvasRef = useRef<HTMLDivElement | null>(null)

  const navigateTo = useCallback(
    (next: NavId, shortcutCourseId: string | null = null) => {
      setActiveShortcutCourseId(shortcutCourseId)
      setHistory((prev) => {
        const current = prev[historyIndex]
        if (current === next) return prev
        const trimmed = prev.slice(0, historyIndex + 1)
        const updated = [...trimmed, next]
        setHistoryIndex(updated.length - 1)
        return updated
      })
    },
    [historyIndex]
  )

  const handleGoBack = useCallback(() => {
    setActiveShortcutCourseId(null)
    setHistoryIndex((idx) => (idx > 0 ? idx - 1 : idx))
  }, [])

  const handleGoForward = useCallback(() => {
    setActiveShortcutCourseId(null)
    setHistoryIndex((idx) => (idx < history.length - 1 ? idx + 1 : idx))
  }, [history.length])

  useEffect(() => {
    canvasRef.current?.scrollTo({ top: 0, behavior: "instant" })
  }, [activeNav])

  // 全局 Ctrl+K / Cmd+K 悬浮搜索快捷键
  useEffect(() => {
    const onKeyDown = (e: KeyboardEvent) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "k") {
        e.preventDefault()
        setPaletteOpen((prev) => !prev)
      }
    }
    window.addEventListener("keydown", onKeyDown)
    return () => window.removeEventListener("keydown", onKeyDown)
  }, [])

  const refreshSnapshot = useCallback(async () => {
    if (!isTauriRuntime()) {
      setLoadingSnapshot(false)
      return
    }
    const epoch = authEpoch.current
    try {
      const data = await getAppState()
      if (epoch !== authEpoch.current) return
      setSnapshot(data)
      setTask(data.task)
      setLogs(data.logs)
    } catch (err) {
      if (epoch !== authEpoch.current) return
      toast.error(`读取桌面内核状态失败: ${String(err)}`)
    } finally {
      if (epoch === authEpoch.current) setLoadingSnapshot(false)
    }
  }, [])

  useEffect(() => {
    void refreshSnapshot()
  }, [refreshSnapshot])

  useEffect(() => {
    let unlistenLog: (() => void) | null = null
    let unlistenTask: (() => void) | null = null
    let disposed = false

    const bind = async () => {
      const uLog = await subscribeLogs((entry) => {
        if (disposed) return
        setLogs((prev) => {
          const next = prev.length >= 400 ? prev.slice(prev.length - 399) : prev
          return [...next, entry]
        })
      })
      const uTask = await subscribeTaskState((payload) => {
        if (disposed) return
        setTask(payload)
        setSnapshot((prev) => (prev ? { ...prev, task: payload } : prev))
        if (!payload.running && payload.exitCode !== null) {
          if (payload.exitCode === 0) {
            toast.success(payload.message)
          } else if (payload.exitCode === 130) {
            toast.info(payload.message)
          } else {
            toast.error(payload.message)
          }
          void refreshSnapshot()
        }
      })
      if (disposed) {
        uLog()
        uTask()
      } else {
        unlistenLog = uLog
        unlistenTask = uTask
      }
    }

    void bind()
    return () => {
      disposed = true
      unlistenLog?.()
      unlistenTask?.()
    }
  }, [refreshSnapshot])

  const handleRefreshStatus = async () => {
    if (loadingStatus) return
    if (!isTauriRuntime()) {
      setSyncError("请在桌面应用中刷新课程进度。")
      toast.error("请在桌面应用中刷新课程进度")
      return
    }
    const epoch = authEpoch.current
    setSyncError(null)
    setLoadingStatus(true)
    try {
      const res = await fetchCourseStatus()
      if (epoch !== authEpoch.current) return
      setCourseStatus(res)
      setSyncedAt(new Date().toLocaleString("zh-CN", { hour12: false }))
      toast.success(
        `已同步 ${res.courses.length} 门课程（${res.sumDone}/${res.sumTotal}，耗时 ${res.elapsedMs} ms）`
      )
    } catch (err) {
      if (epoch !== authEpoch.current) return
      setSyncError(String(err))
      toast.error(String(err))
    } finally {
      if (epoch === authEpoch.current) setLoadingStatus(false)
    }
  }

  const handleRunNetCheck = async () => {
    if (!isTauriRuntime()) return
    setCheckingNet(true)
    try {
      const res = await runNetCheck()
      setNetCheck(res)
      toast.success(
        `直连诊断完成：解析 ${res.resolved}/${res.totalHosts} 域名（${res.totalMs} ms）`
      )
    } catch (err) {
      toast.error(String(err))
    } finally {
      setCheckingNet(false)
    }
  }

  const handleStartStudy = async (params: StudyParams) => {
    try {
      await startStudy(params)
      toast.info("已启动进程内 Rust 自动学习引擎")
    } catch (err) {
      toast.error(String(err))
    }
  }

  const handleRunBridge = async (params: BridgeParams) => {
    try {
      await runPlanABridge(params)
      toast.info("已启动 Plan A 浏览器桥接任务")
      navigateTo("exam")
    } catch (err) {
      toast.error(String(err))
    }
  }

  const handleCancelTask = async () => {
    try {
      const ok = await cancelActiveTask()
      if (ok) {
        toast.info("已发送安全中止信号")
      }
    } catch (err) {
      toast.error(String(err))
    }
  }

  const handleClearLogs = async () => {
    setLogs([])
    if (isTauriRuntime()) {
      try {
        await clearLogs()
      } catch {
        // ignore
      }
    }
  }

  const handleQuickStudy = (courseId?: string) => {
    const target = courseId ?? "all"
    setPrefillCourseId(target)
    navigateTo("study", courseId && courseId !== "all" ? courseId : null)
  }

  const handleBankUpdated = (nextBank: BankStats) => {
    setSnapshot((prev) => (prev ? { ...prev, bank: nextBank } : prev))
  }

  const handleAuthUpdated = (nextAuth: AuthStatusDto) => {
    authEpoch.current += 1
    setAccountView(authEpoch.current)
    setCourseStatus(null)
    setSyncedAt(null)
    setLoadingStatus(false)
    setSyncError(null)
    setActiveShortcutCourseId(null)
    setPrefillCourseId(null)
    setPaletteOpen(false)
    setSnapshot((prev) => (prev ? { ...prev, auth: nextAuth } : prev))
    if (!snapshot) void refreshSnapshot()
  }

  const toggleTheme = () => {
    setTheme(theme === "light" ? "dark" : "light")
  }

  const handleToggleSidebar = () => {
    if (window.innerWidth < 1024) {
      setMobileNavOpen((v) => !v)
    } else {
      setSidebarOpen((v) => !v)
    }
  }

  const bankTotal = useMemo(() => {
    if (!snapshot) return 0
    return (
      snapshot.bank.exam_count +
      snapshot.bank.quiz_by_title +
      snapshot.bank.video_count
    )
  }, [snapshot])

  const shortcutCourses = useMemo(() => {
    if (!courseStatus) return []
    return courseStatus.courses.slice(0, 6)
  }, [courseStatus])

  const renderSidebarContent = (onPick?: () => void) => (
    <div className="flex h-full flex-col gap-3 bg-frame px-2.5 pt-2 pb-3 select-none">
      {/* 顶部主动作入口（对齐 Survey GT “+ 新建测量”） */}
      <Button
        type="button"
        variant="outline"
        className="h-9 w-full justify-start border-border bg-card px-3 text-sm font-medium text-foreground hover:bg-accent"
        onClick={() => {
          handleQuickStudy("all")
          onPick?.()
        }}
      >
        <Plus data-icon="inline-start" />
        新建学习任务
      </Button>

      {/* 核心主导航 */}
      <nav className="flex flex-col gap-0.5" aria-label="主导航">
        {PRIMARY_NAV_ITEMS.map(({ id, label, icon: Icon }) => {
          const isActive = activeNav === id && !activeShortcutCourseId
          const count =
            id === "overview" && courseStatus
              ? courseStatus.courses.length
              : id === "bank" && snapshot
                ? bankTotal
                : null

          return (
            <button
              key={id}
              type="button"
              aria-current={isActive ? "page" : undefined}
              onClick={() => {
                navigateTo(id)
                onPick?.()
              }}
              className={cn(
                "flex h-9 w-full items-center gap-2.5 rounded-md border px-2.5 text-sm transition-colors",
                isActive
                  ? "border-sidebar-active-border bg-sidebar-active font-medium text-foreground"
                  : "border-transparent text-muted-foreground hover:bg-accent/60 hover:text-foreground"
              )}
            >
              <Icon className="size-4 shrink-0 opacity-85" />
              <span className="min-w-0 flex-1 truncate text-left">{label}</span>
              {count !== null && (
                <span className="rounded-xs border border-border/80 bg-card px-1.5 py-0.5 font-mono text-[11px] leading-none text-muted-foreground tabular-nums">
                  {count}
                </span>
              )}
            </button>
          )
        })}
      </nav>

      {/* 中部快捷课程 / 常用诊断区 */}
      <div className="flex min-h-0 flex-1 flex-col gap-1.5 overflow-y-auto pt-1">
        <div className="flex items-center justify-between px-2.5 text-xs text-muted-foreground">
          <span>{shortcutCourses.length > 0 ? "课程直达" : "快捷操作"}</span>
          {shortcutCourses.length > 0 && (
            <span className="font-mono text-[11px] tabular-nums">
              {shortcutCourses.length}/{courseStatus?.courses.length ?? 0}
            </span>
          )}
        </div>

        {shortcutCourses.length > 0 ? (
          <div className="flex flex-col gap-0.5">
            {shortcutCourses.map((course) => {
              const isSelected =
                activeNav === "study" &&
                activeShortcutCourseId === course.courseId
              const isDone = isComplete(course.statusCode)
              return (
                <button
                  key={`${course.courseId}-${course.clazzId}`}
                  type="button"
                  onClick={() => {
                    handleQuickStudy(course.courseId)
                    onPick?.()
                  }}
                  className={cn(
                    "flex h-8 w-full items-center gap-2 rounded-md border px-2.5 text-xs transition-colors",
                    isSelected
                      ? "border-sidebar-active-border bg-sidebar-active font-medium text-foreground"
                      : "border-transparent text-muted-foreground hover:bg-accent/60 hover:text-foreground"
                  )}
                >
                  <BookOpen className="size-3.5 shrink-0 opacity-75" />
                  <span className="min-w-0 flex-1 truncate text-left">
                    {course.title}
                  </span>
                  <span
                    className={cn(
                      "shrink-0 font-mono text-[11px] tabular-nums",
                      isDone ? "text-signal" : "text-muted-foreground"
                    )}
                  >
                    {coursePercent(course)}
                  </span>
                </button>
              )
            })}
          </div>
        ) : (
          <div className="flex flex-col gap-0.5">
            <button
              type="button"
              onClick={() => {
                void handleRefreshStatus()
                onPick?.()
              }}
              className="flex h-8 w-full items-center gap-2 rounded-md border border-transparent px-2.5 text-xs text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground"
            >
              <RefreshCw className="size-3.5 shrink-0 opacity-75" />
              <span className="truncate">同步平台课程进度</span>
            </button>
            <button
              type="button"
              onClick={() => {
                navigateTo("settings")
                void handleRunNetCheck()
                onPick?.()
              }}
              className="flex h-8 w-full items-center gap-2 rounded-md border border-transparent px-2.5 text-xs text-muted-foreground transition-colors hover:bg-accent/60 hover:text-foreground"
            >
              <Network className="size-3.5 shrink-0 opacity-75" />
              <span className="truncate">FlClash 直连诊断</span>
            </button>
          </div>
        )}
      </div>

      {/* 底部固定设置与内核实时状态 */}
      <div className="flex flex-col gap-1.5 pt-2">
        <Separator />
        <button
          type="button"
          aria-current={activeNav === "settings" ? "page" : undefined}
          onClick={() => {
            navigateTo("settings")
            onPick?.()
          }}
          className={cn(
            "flex h-9 w-full items-center gap-2.5 rounded-md border px-2.5 text-sm transition-colors",
            activeNav === "settings" && !activeShortcutCourseId
              ? "border-sidebar-active-border bg-sidebar-active font-medium text-foreground"
              : "border-transparent text-muted-foreground hover:bg-accent/60 hover:text-foreground"
          )}
        >
          <Settings className="size-4 shrink-0 opacity-85" />
          <span className="min-w-0 flex-1 truncate text-left">凭据与直连</span>
        </button>

        <div
          className="flex items-center gap-2 px-2.5 py-1 text-xs text-muted-foreground"
          role="status"
          title={task.message}
        >
          <span
            className={cn(
              "size-2 shrink-0 rounded-full",
              task.running ? "bg-primary" : "bg-signal"
            )}
          />
          <span className="truncate">
            {task.running ? task.message : "内核空闲就绪"}
          </span>
        </div>
      </div>
    </div>
  )

  return (
    <div className="flex h-screen w-screen flex-col overflow-hidden bg-frame text-foreground">
      {/* 44px 反重力单行无边框顶栏 */}
      <WindowTitleBar
        activeLabel={NAV_LABELS[activeNav]}
        sidebarOpen={sidebarOpen}
        canGoBack={historyIndex > 0}
        canGoForward={historyIndex < history.length - 1}
        loadingStatus={loadingStatus}
        logCount={logs.length}
        task={task}
        theme={theme}
        onToggleSidebar={handleToggleSidebar}
        onGoBack={handleGoBack}
        onGoForward={handleGoForward}
        onOpenSearch={() => setPaletteOpen(true)}
        onRefreshStatus={() => void handleRefreshStatus()}
        onQuickStudy={() => handleQuickStudy("all")}
        onRunNetCheck={() => {
          navigateTo("settings")
          void handleRunNetCheck()
        }}
        onOpenBank={() => navigateTo("bank")}
        onOpenLogs={() => setLogSheetOpen(true)}
        onToggleTheme={toggleTheme}
      />

      {/* 下方主体：无缝左侧栏 + 内嵌 Graphite 主画布 */}
      <div className="flex min-h-0 flex-1 overflow-hidden">
        <aside
          aria-label="桌面侧边栏"
          className={cn(
            "hidden shrink-0 overflow-hidden bg-frame transition-[width,opacity] duration-150 ease-out lg:flex lg:flex-col",
            sidebarOpen ? "w-[220px] opacity-100" : "pointer-events-none w-0 opacity-0"
          )}
        >
          <div className="h-full w-[220px]">{renderSidebarContent()}</div>
        </aside>

        <main
          ref={canvasRef}
          className={cn(
            "min-h-0 min-w-0 flex-1 overflow-y-auto border-t border-border bg-background",
            sidebarOpen && "lg:rounded-tl-[8px] lg:border-l"
          )}
        >
          <div className="mx-auto w-full max-w-[1440px] px-4 py-4 sm:px-6 sm:py-5">
            <Suspense key={activeNav} fallback={<ViewLoading />}>
              <div className="cx-view-enter">
                {activeNav === "overview" && (
                  <OverviewView
                    key={accountView}
                    snapshot={snapshot}
                    courseStatus={courseStatus}
                    syncedAt={syncedAt}
                    netCheck={netCheck}
                    loadingStatus={loadingStatus}
                    syncError={syncError}
                    loadingSnapshot={loadingSnapshot}
                    onRefreshStatus={handleRefreshStatus}
                    onQuickStudy={handleQuickStudy}
                    onCancelTask={handleCancelTask}
                    onOpenSettings={() => navigateTo("settings")}
                  />
                )}

                {activeNav === "study" && (
                  <StudyView
                    key={accountView}
                    config={snapshot?.config ?? null}
                    task={task}
                    logs={logs}
                    prefillCourseId={prefillCourseId}
                    onStartStudy={handleStartStudy}
                    onCancelTask={handleCancelTask}
                    onClearLogs={handleClearLogs}
                  />
                )}

                {activeNav === "bank" && (
                  <BankView
                    bank={snapshot?.bank ?? null}
                    hasPythonBridge={snapshot?.hasPythonBridge ?? false}
                    taskRunning={task.running}
                    onBankUpdated={handleBankUpdated}
                    onRunBridge={handleRunBridge}
                  />
                )}

                {activeNav === "exam" && (
                  <ExamView
                    hasPythonBridge={snapshot?.hasPythonBridge ?? false}
                    task={task}
                    logs={logs}
                    onRunBridge={handleRunBridge}
                    onCancelTask={handleCancelTask}
                    onClearLogs={handleClearLogs}
                  />
                )}

                {activeNav === "settings" && (
                  <SettingsView
                    snapshot={snapshot}
                    netCheck={netCheck}
                    checkingNet={checkingNet}
                    onRunNetCheck={handleRunNetCheck}
                    onAuthUpdated={handleAuthUpdated}
                  />
                )}
              </div>
            </Suspense>
          </div>
        </main>
      </div>

      {/* 窄屏侧边栏抽屉 */}
      <Sheet open={mobileNavOpen} onOpenChange={setMobileNavOpen}>
        <SheetContent side="left" className="w-[240px] gap-0 border-r border-border bg-frame p-0">
          <SheetHeader className="flex h-11 shrink-0 flex-row items-center border-b border-border px-3.5 py-0 text-left">
            <SheetTitle className="text-sm font-medium text-foreground">超星控制台</SheetTitle>
            <SheetDescription className="sr-only">切换控制台视图或快捷课程</SheetDescription>
          </SheetHeader>
          <div className="min-h-0 flex-1 overflow-hidden">
            {renderSidebarContent(() => setMobileNavOpen(false))}
          </div>
        </SheetContent>
      </Sheet>

      {/* 全局实时日志抽屉 */}
      <Sheet open={logSheetOpen} onOpenChange={setLogSheetOpen}>
        <SheetContent
          side="right"
          className="flex w-full flex-col gap-0 border-l border-border bg-card p-0 sm:max-w-2xl"
        >
          <SheetHeader className="border-b border-border px-5 py-3.5 text-left">
            <SheetTitle className="text-base">实时运行日志</SheetTitle>
            <SheetDescription className="text-xs">
              按级别筛选 Rust 内核与浏览器桥接输出，保留最近 400 条。
            </SheetDescription>
          </SheetHeader>
          <div className="flex min-h-0 flex-1 flex-col">
            <LogConsole
              logs={logs}
              onClear={handleClearLogs}
              heightClass="min-h-0 flex-1"
              title="输出流"
              className="flex-1 rounded-none border-0"
            />
          </div>
        </SheetContent>
      </Sheet>

      {/* Ctrl+K 全局居中悬浮搜索浮层 */}
      <CommandPalette
        key={accountView}
        open={paletteOpen}
        onOpenChange={setPaletteOpen}
        courses={courseStatus?.courses ?? []}
        onNavigate={(nav) => navigateTo(nav)}
        onQuickStudy={handleQuickStudy}
        onRefreshStatus={() => void handleRefreshStatus()}
        onRunNetCheck={() => void handleRunNetCheck()}
        onOpenLogs={() => setLogSheetOpen(true)}
        onToggleTheme={toggleTheme}
      />
    </div>
  )
}
