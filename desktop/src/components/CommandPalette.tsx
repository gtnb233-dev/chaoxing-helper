import { coursePercent } from "@/lib/progress"
import { useEffect, useMemo, useRef, useState } from "react"
import {
  BookOpen,
  CornerDownLeft,
  Database,
  GraduationCap,
  LayoutDashboard,
  Moon,
  Network,
  PlayCircle,
  RefreshCw,
  Search,
  ShieldCheck,
  Terminal,
  X,
  type LucideIcon,
} from "lucide-react"
import { toast } from "sonner"
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from "@/components/ui/dialog"
import {
  InputGroup,
  InputGroupAddon,
  InputGroupButton,
  InputGroupInput,
} from "@/components/ui/input-group"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Separator } from "@/components/ui/separator"
import { Spinner } from "@/components/ui/spinner"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import {
  bankSearch,
  isTauriRuntime,
  type BankSearchHit,
  type CourseStatusRowDto,
} from "@/lib/api"
import { cn } from "@/lib/utils"

export type PaletteNavId = "overview" | "study" | "bank" | "exam" | "settings"
type PaletteScope = "all" | "pages" | "courses" | "bank" | "actions"

interface PaletteEntry {
  id: string
  group: "页面" | "课程" | "题库" | "操作"
  title: string
  subtitle: string
  badge?: string
  icon: LucideIcon
  run: () => void
}

interface CommandPaletteProps {
  open: boolean
  onOpenChange: (open: boolean) => void
  courses: CourseStatusRowDto[]
  onNavigate: (nav: PaletteNavId) => void
  onQuickStudy: (courseId?: string) => void
  onRefreshStatus: () => void
  onRunNetCheck: () => void
  onOpenLogs: () => void
  onToggleTheme: () => void
}

const PAGE_DEFS: Array<{
  id: PaletteNavId
  title: string
  subtitle: string
  keywords: string
  icon: LucideIcon
}> = [
  {
    id: "overview",
    title: "学习总览",
    subtitle: "查看全部课程任务点与同步状态",
    keywords: "overview zonglan zl kecheng 课程 进度 首页",
    icon: LayoutDashboard,
  },
  {
    id: "study",
    title: "自动学习",
    subtitle: "配置并发、倍速、协议通道并启动学习",
    keywords: "study xuexi xx shuke 刷课 挂机 协议 浏览器",
    icon: PlayCircle,
  },
  {
    id: "bank",
    title: "本地题库",
    subtitle: "统计、关键词检索、合并与导出题库",
    keywords: "bank tiku tk sousuo 搜题 合并 导出",
    icon: Database,
  },
  {
    id: "exam",
    title: "在线考试",
    subtitle: "待做考试、安全重考、续考交卷与查卷收割",
    keywords: "exam kaoshi ks chongkao 重考 续考 收割",
    icon: GraduationCap,
  },
  {
    id: "settings",
    title: "凭据与直连",
    subtitle: "Windows 凭据管理、FlClash 直连诊断与主题",
    keywords: "settings shezhi sz pingju 直连 网卡 主题 账号 密码",
    icon: ShieldCheck,
  },
]

export function CommandPalette({
  open,
  onOpenChange,
  courses,
  onNavigate,
  onQuickStudy,
  onRefreshStatus,
  onRunNetCheck,
  onOpenLogs,
  onToggleTheme,
}: CommandPaletteProps) {
  const [query, setQuery] = useState("")
  const [scope, setScope] = useState<PaletteScope>("all")
  const [selectedIndex, setSelectedIndex] = useState(0)
  const [bankHits, setBankHits] = useState<BankSearchHit[]>([])
  const [searchingBank, setSearchingBank] = useState(false)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const listRef = useRef<HTMLDivElement | null>(null)

  useEffect(() => {
    if (open) {
      setSelectedIndex(0)
      requestAnimationFrame(() => inputRef.current?.focus())
    } else {
      setQuery("")
      setBankHits([])
    }
  }, [open])

  useEffect(() => {
    const trimmed = query.trim()
    if (!open || !isTauriRuntime()) {
      setBankHits([])
      setSearchingBank(false)
      return
    }
    if (scope !== "all" && scope !== "bank") {
      setBankHits([])
      setSearchingBank(false)
      return
    }
    if (trimmed.length < 2) {
      setBankHits([])
      setSearchingBank(false)
      return
    }

    let cancelled = false
    const timer = window.setTimeout(async () => {
      setSearchingBank(true)
      try {
        const res = await bankSearch(trimmed, 8)
        if (!cancelled) {
          setBankHits(res.hits)
        }
      } catch {
        if (!cancelled) setBankHits([])
      } finally {
        if (!cancelled) setSearchingBank(false)
      }
    }, 180)

    return () => {
      cancelled = true
      window.clearTimeout(timer)
    }
  }, [open, query, scope])

  const entries = useMemo<PaletteEntry[]>(() => {
    const q = query.trim().toLowerCase()
    const list: PaletteEntry[] = []

    const closeAnd = (fn: () => void) => () => {
      onOpenChange(false)
      fn()
    }

    if (scope === "all" || scope === "pages") {
      for (const p of PAGE_DEFS) {
        const hay = `${p.title} ${p.subtitle} ${p.keywords}`.toLowerCase()
        if (!q || hay.includes(q)) {
          list.push({
            id: `page-${p.id}`,
            group: "页面",
            title: p.title,
            subtitle: p.subtitle,
            icon: p.icon,
            run: closeAnd(() => onNavigate(p.id)),
          })
        }
      }
    }

    if (scope === "all" || scope === "actions") {
      const actions: Array<{
        id: string
        title: string
        subtitle: string
        keywords: string
        icon: LucideIcon
        run: () => void
      }> = [
        {
          id: "act-refresh",
          title: "刷新平台课程进度",
          subtitle: "仅只读拉取学习通课程完成率，不修改学习记录",
          keywords: "refresh shuaxin 同步 进度",
          icon: RefreshCw,
          run: closeAnd(onRefreshStatus),
        },
        {
          id: "act-study-all",
          title: "进入全部课程自动学习",
          subtitle: "打开自动学习并预填课程范围 all",
          keywords: "study start 启动 全部 学习",
          icon: PlayCircle,
          run: closeAnd(() => onQuickStudy("all")),
        },
        {
          id: "act-net",
          title: "运行 FlClash 直连诊断",
          subtitle: "检测物理网卡绑定与 AliDNS DoH 域名解析",
          keywords: "net dns doh flclash 诊断 网络",
          icon: Network,
          run: closeAnd(() => {
            onNavigate("settings")
            onRunNetCheck()
          }),
        },
        {
          id: "act-logs",
          title: "打开实时运行日志",
          subtitle: "查看最近 400 条 Rust 内核与浏览器桥接输出",
          keywords: "log rizhi 控制台 终端",
          icon: Terminal,
          run: closeAnd(onOpenLogs),
        },
        {
          id: "act-theme",
          title: "切换墨黑 / 纸白主题",
          subtitle: "在 Graphite 深色与 Paper-White 浅色间切换",
          keywords: "theme zhuti 深色 浅色 墨黑 纸白",
          icon: Moon,
          run: closeAnd(onToggleTheme),
        },
      ]

      for (const act of actions) {
        const hay = `${act.title} ${act.subtitle} ${act.keywords}`.toLowerCase()
        if (!q || hay.includes(q)) {
          list.push({
            id: act.id,
            group: "操作",
            title: act.title,
            subtitle: act.subtitle,
            icon: act.icon,
            run: act.run,
          })
        }
      }
    }

    if (scope === "all" || scope === "courses") {
      const matched = courses
        .filter((c) => {
          if (!q) return true
          return (
            c.title.toLowerCase().includes(q) ||
            c.courseId.toLowerCase().includes(q) ||
            c.teacher.toLowerCase().includes(q)
          )
        })
        .slice(0, scope === "courses" ? 20 : 6)

      for (const c of matched) {
        list.push({
          id: `course-${c.courseId}-${c.clazzId}`,
          group: "课程",
          title: c.title,
          subtitle: `${c.courseId}${c.teacher ? ` · ${c.teacher}` : ""}`,
          badge: c.statusCode === "UNKNOWN" || c.statusCode === "NO_TASKS"
            ? c.statusZh
            : `${c.done}/${c.total} (${coursePercent(c)})`,
          icon: BookOpen,
          run: closeAnd(() => onQuickStudy(c.courseId)),
        })
      }
    }

    if (scope === "all" || scope === "bank") {
      for (let i = 0; i < bankHits.length; i++) {
        const hit = bankHits[i]
        list.push({
          id: `bank-${i}-${hit.source}`,
          group: "题库",
          title: hit.key,
          subtitle: `答案：${hit.answer}`,
          badge: hit.source,
          icon: Database,
          run: closeAnd(() => {
            if (navigator.clipboard?.writeText) {
              void navigator.clipboard.writeText(hit.answer).catch(() => {})
              toast.success("已复制题库标准答案并跳转题库页")
            }
            onNavigate("bank")
          }),
        })
      }
    }

    return list
  }, [
    query,
    scope,
    courses,
    bankHits,
    onOpenChange,
    onNavigate,
    onQuickStudy,
    onRefreshStatus,
    onRunNetCheck,
    onOpenLogs,
    onToggleTheme,
  ])

  useEffect(() => {
    setSelectedIndex(0)
  }, [entries.length, scope, query])

  useEffect(() => {
    const activeEl = listRef.current?.querySelector<HTMLElement>(
      '[aria-selected="true"]'
    )
    activeEl?.scrollIntoView({ block: "nearest" })
  }, [selectedIndex])

  const handleKeyDown = (e: React.KeyboardEvent) => {
    if (e.key === "ArrowDown") {
      e.preventDefault()
      if (entries.length > 0) {
        setSelectedIndex((prev) => (prev + 1) % entries.length)
      }
    } else if (e.key === "ArrowUp") {
      e.preventDefault()
      if (entries.length > 0) {
        setSelectedIndex((prev) => (prev - 1 + entries.length) % entries.length)
      }
    } else if (e.key === "Enter") {
      e.preventDefault()
      entries[selectedIndex]?.run()
    }
  }

  return (
    <Dialog open={open} onOpenChange={onOpenChange}>
      <DialogContent
        showCloseButton={false}
        onKeyDown={handleKeyDown}
        className="top-[18%] translate-y-0 gap-0 overflow-hidden border-border bg-card p-0 sm:max-w-2xl"
      >
        <DialogTitle className="sr-only">全局命令与资源搜索</DialogTitle>
        <DialogDescription className="sr-only">
          在当前页面居中检索视图、已同步课程、本地题库与快捷操作
        </DialogDescription>

        {/* 搜索输入栏 */}
        <div className="flex flex-col gap-2.5 p-3">
          <InputGroup className="h-10 bg-input-surface">
            <InputGroupAddon align="inline-start">
              {searchingBank ? <Spinner /> : <Search />}
            </InputGroupAddon>
            <InputGroupInput
              ref={inputRef}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              placeholder="搜索页面、课程名称/ID、本地题库（≥2字）或快捷操作…"
              aria-label="全局搜索关键词"
            />
            <InputGroupAddon align="inline-end">
              {query && (
                <InputGroupButton
                  size="icon-xs"
                  aria-label="清空搜索"
                  onClick={() => setQuery("")}
                >
                  <X />
                </InputGroupButton>
              )}
              <kbd className="rounded-xs border border-border bg-card px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground">
                Esc
              </kbd>
            </InputGroupAddon>
          </InputGroup>

          {/* 范围筛选胶囊（纯平 6px） */}
          <div className="flex items-center justify-between gap-2">
            <ToggleGroup
              type="single"
              variant="outline"
              size="sm"
              value={scope}
              onValueChange={(val) => {
                if (val) setScope(val as PaletteScope)
              }}
              aria-label="搜索范围"
            >
              <ToggleGroupItem value="all">全部</ToggleGroupItem>
              <ToggleGroupItem value="pages">页面</ToggleGroupItem>
              <ToggleGroupItem value="courses">
                课程{courses.length > 0 ? ` (${courses.length})` : ""}
              </ToggleGroupItem>
              <ToggleGroupItem value="bank">题库</ToggleGroupItem>
              <ToggleGroupItem value="actions">操作</ToggleGroupItem>
            </ToggleGroup>

            <span className="hidden font-mono text-xs text-muted-foreground sm:inline">
              ↑↓ 选择 · Enter 执行
            </span>
          </div>
        </div>

        <Separator />

        {/* 结果列表 */}
        <ScrollArea className="max-h-[380px] bg-background">
          {entries.length === 0 ? (
            <div className="flex flex-col items-center justify-center gap-1 py-12 text-center">
              <p className="text-sm font-medium text-foreground">未找到匹配项</p>
              <p className="text-xs text-muted-foreground">
                {scope === "bank" && query.trim().length < 2
                  ? "请输入至少 2 个字符以检索本地题库"
                  : scope === "courses" && courses.length === 0
                    ? "尚未同步课程列表，可先执行“刷新平台课程进度”"
                    : "尝试更换关键词或切换范围筛选"}
              </p>
            </div>
          ) : (
            <div
              ref={listRef}
              className="flex flex-col gap-0.5 p-2"
              role="listbox"
              aria-label="搜索结果"
            >
              {entries.map((item, idx) => {
                const Icon = item.icon
                const active = idx === selectedIndex
                return (
                  <button
                    key={item.id}
                    type="button"
                    role="option"
                    aria-selected={active}
                    onMouseEnter={() => setSelectedIndex(idx)}
                    onClick={item.run}
                    className={cn(
                      "flex w-full items-center gap-3 rounded-md border px-3 py-2 text-left transition-colors",
                      active
                        ? "border-primary/40 bg-primary-tint text-foreground"
                        : "border-transparent bg-transparent text-foreground hover:bg-accent"
                    )}
                  >
                    <Icon className="size-4 shrink-0 text-muted-foreground" />
                    <div className="flex min-w-0 flex-1 flex-col gap-0.5">
                      <span className="truncate text-sm font-medium">
                        {item.title}
                      </span>
                      <span className="truncate text-xs text-muted-foreground">
                        {item.subtitle}
                      </span>
                    </div>
                    <div className="flex shrink-0 items-center gap-2">
                      {item.badge && (
                        <span className="rounded-xs border border-border bg-card px-1.5 py-0.5 font-mono text-[11px] text-muted-foreground tabular-nums">
                          {item.badge}
                        </span>
                      )}
                      <span className="font-mono text-[11px] text-muted-foreground">
                        {item.group}
                      </span>
                      {active && (
                        <CornerDownLeft className="size-3.5 text-primary" />
                      )}
                    </div>
                  </button>
                )
              })}
            </div>
          )}
        </ScrollArea>
      </DialogContent>
    </Dialog>
  )
}
