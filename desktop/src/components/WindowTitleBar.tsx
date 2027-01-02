import { useEffect, useState } from "react"
import { getCurrentWindow } from "@tauri-apps/api/window"
import {
  ArrowLeft,
  ArrowRight,
  ChevronDown,
  Copy,
  Database,
  Download,
  Minus,
  Moon,
  Network,
  PanelLeft,
  PlayCircle,
  RefreshCw,
  Search,
  Square,
  Sun,
  Terminal,
  X,
} from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuGroup,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuShortcut,
  DropdownMenuTrigger,
} from "@/components/ui/dropdown-menu"
import { Spinner } from "@/components/ui/spinner"
import {
  Tooltip,
  TooltipContent,
  TooltipTrigger,
} from "@/components/ui/tooltip"
import { isTauriRuntime, type TaskStatePayload } from "@/lib/api"
import { cn } from "@/lib/utils"

interface WindowTitleBarProps {
  activeLabel: string
  sidebarOpen: boolean
  canGoBack: boolean
  canGoForward: boolean
  loadingStatus: boolean
  logCount: number
  task: TaskStatePayload
  theme: string | undefined
  onToggleSidebar: () => void
  onGoBack: () => void
  onGoForward: () => void
  onOpenSearch: () => void
  onRefreshStatus: () => void
  onQuickStudy: () => void
  onRunNetCheck: () => void
  onOpenBank: () => void
  onOpenLogs: () => void
  onToggleTheme: () => void
}

export function WindowTitleBar({
  activeLabel,
  sidebarOpen,
  canGoBack,
  canGoForward,
  loadingStatus,
  logCount,
  task,
  theme,
  onToggleSidebar,
  onGoBack,
  onGoForward,
  onOpenSearch,
  onRefreshStatus,
  onQuickStudy,
  onRunNetCheck,
  onOpenBank,
  onOpenLogs,
  onToggleTheme,
}: WindowTitleBarProps) {
  const [isMaximized, setIsMaximized] = useState(false)
  const inTauri = isTauriRuntime()

  useEffect(() => {
    if (!inTauri) return
    const appWindow = getCurrentWindow()
    let active = true
    let unlisten: (() => void) | null = null

    const syncMax = async () => {
      try {
        const maximized = await appWindow.isMaximized()
        if (active) setIsMaximized(maximized)
      } catch {
        // ignore outside native window
      }
    }

    void syncMax()
    void appWindow
      .onResized(() => {
        void syncMax()
      })
      .then((fn) => {
        if (active) unlisten = fn
        else fn()
      })
      .catch(() => {})

    return () => {
      active = false
      unlisten?.()
    }
  }, [inTauri])

  const handleMinimize = () => {
    if (!inTauri) return
    void getCurrentWindow().minimize()
  }

  const handleToggleMaximize = () => {
    if (!inTauri) return
    void getCurrentWindow().toggleMaximize()
  }

  const handleClose = () => {
    if (!inTauri) return
    void getCurrentWindow().close()
  }

  const themeHint = theme === "light" ? "切换到墨黑深色" : "切换到纸白浅色"

  return (
    <header className="flex h-11 shrink-0 select-none items-center bg-frame text-foreground">
      {/* 左侧品牌与导航控制组：侧栏展开时固定 220px，确保面包屑与下方画布左缘垂直对齐 */}
      <div
        className={cn(
          "flex h-full shrink-0 items-center gap-0.5 px-2.5 transition-[width] duration-150 ease-out",
          sidebarOpen ? "lg:w-[220px]" : "w-auto"
        )}
      >
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 gap-1 px-1.5 text-muted-foreground hover:bg-accent hover:text-foreground"
              aria-label="应用菜单"
            >
              <span className="flex size-5 items-center justify-center rounded-[4px] border border-border bg-card font-mono text-[10px] font-bold tracking-tight text-foreground">
                CX
              </span>
              <ChevronDown className="size-3.5 opacity-75" />
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="start" className="w-56">
            <DropdownMenuLabel>超星学习控制台</DropdownMenuLabel>
            <DropdownMenuGroup>
              <DropdownMenuItem onSelect={onRefreshStatus} disabled={loadingStatus}>
                <RefreshCw />
                刷新平台进度
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={onQuickStudy}>
                <PlayCircle />
                启动自动学习
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={onOpenBank}>
                <Database />
                管理本地题库
              </DropdownMenuItem>
            </DropdownMenuGroup>
            <DropdownMenuSeparator />
            <DropdownMenuGroup>
              <DropdownMenuItem onSelect={onOpenSearch}>
                <Search />
                全局搜索与命令
                <DropdownMenuShortcut>Ctrl+K</DropdownMenuShortcut>
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={onOpenLogs}>
                <Terminal />
                打开实时日志 ({logCount})
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={onRunNetCheck}>
                <Network />
                运行 FlClash 直连诊断
              </DropdownMenuItem>
              <DropdownMenuItem onSelect={onToggleTheme}>
                {theme === "light" ? <Moon /> : <Sun />}
                {themeHint}
              </DropdownMenuItem>
            </DropdownMenuGroup>
            <DropdownMenuSeparator />
            <DropdownMenuLabel className="font-mono font-normal">
              v1.0.0 · Tauri v2 · cx-native
            </DropdownMenuLabel>
          </DropdownMenuContent>
        </DropdownMenu>

        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="size-7 text-muted-foreground hover:bg-accent hover:text-foreground"
              aria-label={sidebarOpen ? "折叠左侧栏" : "展开左侧栏"}
              onClick={onToggleSidebar}
            >
              <PanelLeft />
            </Button>
          </TooltipTrigger>
          <TooltipContent>{sidebarOpen ? "折叠左侧栏" : "展开左侧栏"}</TooltipContent>
        </Tooltip>

        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="size-7 text-muted-foreground hover:bg-accent hover:text-foreground"
              aria-label="后退"
              disabled={!canGoBack}
              onClick={onGoBack}
            >
              <ArrowLeft />
            </Button>
          </TooltipTrigger>
          <TooltipContent>后退</TooltipContent>
        </Tooltip>

        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="size-7 text-muted-foreground hover:bg-accent hover:text-foreground"
              aria-label="前进"
              disabled={!canGoForward}
              onClick={onGoForward}
            >
              <ArrowRight />
            </Button>
          </TooltipTrigger>
          <TooltipContent>前进</TooltipContent>
        </Tooltip>

        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="size-7 text-muted-foreground hover:bg-accent hover:text-foreground"
              aria-label="全局搜索 (Ctrl+K)"
              onClick={onOpenSearch}
            >
              <Search />
            </Button>
          </TooltipTrigger>
          <TooltipContent>全局搜索 (Ctrl+K)</TooltipContent>
        </Tooltip>
      </div>

      {/* 中间面包屑与原生拖动区（Tauri v2 drag.js 原生支持拖动与双击最大化） */}
      <div
        data-tauri-drag-region
        className="flex h-full min-w-0 flex-1 items-center gap-2 px-1"
      >
        <div
          data-tauri-drag-region
          className="flex min-w-0 items-center gap-1.5 text-sm"
        >
          <span
            data-tauri-drag-region
            className="hidden shrink-0 text-muted-foreground sm:inline"
          >
            超星控制台
          </span>
          <span
            data-tauri-drag-region
            className="hidden shrink-0 text-muted-foreground/60 sm:inline"
          >
            /
          </span>
          <span
            data-tauri-drag-region
            className="truncate font-medium text-foreground"
          >
            {activeLabel}
          </span>
        </div>

        {task.running && (
          <div
            data-tauri-drag-region
            className="ml-2 hidden items-center gap-1.5 rounded-md border border-primary/40 bg-primary-tint px-2 py-0.5 text-xs text-primary md:flex"
          >
            <span className="size-1.5 rounded-full bg-primary" />
            <span className="max-w-52 truncate">{task.message}</span>
          </div>
        )}
      </div>

      {/* 右侧无边框纯平工具组 */}
      <div className="flex h-full shrink-0 items-center gap-1 pr-1.5">
        <Button
          type="button"
          variant="ghost"
          size="sm"
          className="hidden h-7 gap-1.5 px-2.5 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-foreground sm:inline-flex"
          onClick={onRefreshStatus}
          disabled={loadingStatus}
        >
          {loadingStatus ? (
            <Spinner data-icon="inline-start" />
          ) : (
            <RefreshCw data-icon="inline-start" />
          )}
          刷新进度
        </Button>

        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="sm"
              className="h-7 gap-1.5 px-2 text-xs font-medium text-muted-foreground hover:bg-accent hover:text-foreground"
              onClick={onOpenLogs}
              aria-label={`打开运行日志 (${logCount})`}
            >
              <Terminal data-icon="inline-start" />
              <span className="hidden md:inline">日志</span>
              <span className="font-mono tabular-nums">{logCount}</span>
            </Button>
          </TooltipTrigger>
          <TooltipContent>打开实时运行日志</TooltipContent>
        </Tooltip>

        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="size-7 text-muted-foreground hover:bg-accent hover:text-foreground"
              aria-label={themeHint}
              onClick={onToggleTheme}
            >
              {theme === "light" ? <Moon /> : <Sun />}
            </Button>
          </TooltipTrigger>
          <TooltipContent>{themeHint}</TooltipContent>
        </Tooltip>

        <Tooltip>
          <TooltipTrigger asChild>
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              className="hidden size-7 text-muted-foreground hover:bg-accent hover:text-foreground sm:inline-flex"
              aria-label="进入题库管理"
              onClick={onOpenBank}
            >
              <Download />
            </Button>
          </TooltipTrigger>
          <TooltipContent>本地题库管理与导出</TooltipContent>
        </Tooltip>
      </div>

      {/* 原生 Windows 11 标题栏三键（46x44px） */}
      <div className="flex h-full shrink-0 items-stretch">
        <button
          type="button"
          onClick={handleMinimize}
          aria-label="最小化窗口"
          className="flex h-full w-[46px] items-center justify-center text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none"
        >
          <Minus className="size-3.5" />
        </button>
        <button
          type="button"
          onClick={handleToggleMaximize}
          aria-label={isMaximized ? "还原窗口" : "最大化窗口"}
          className="flex h-full w-[46px] items-center justify-center text-muted-foreground transition-colors hover:bg-accent hover:text-foreground focus-visible:outline-none"
        >
          {isMaximized ? (
            <Copy className="size-3" />
          ) : (
            <Square className="size-3" />
          )}
        </button>
        <button
          type="button"
          onClick={handleClose}
          aria-label="关闭窗口"
          className="flex h-full w-[46px] items-center justify-center text-muted-foreground transition-colors hover:bg-win-close hover:text-win-close-foreground focus-visible:outline-none"
        >
          <X className="size-4" />
        </button>
      </div>
    </header>
  )
}
