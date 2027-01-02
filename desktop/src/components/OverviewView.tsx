import { coursePercent, isComplete, summarizeProgress } from "@/lib/progress"
import { useMemo, useState } from "react"
import {
  ArrowRight,
  ArrowUpRight,
  BookOpen,
  CircleAlert,
  LibraryBig,
  Play,
  Radio,
  RefreshCw,
  Search,
  ShieldCheck,
  SlidersHorizontal,
  Square,
  X,
} from "lucide-react"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import {
  InputGroup,
  InputGroupAddon,
  InputGroupButton,
  InputGroupInput,
} from "@/components/ui/input-group"
import { Progress } from "@/components/ui/progress"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { cn } from "@/lib/utils"
import type {
  CourseStatusResultDto,
  DashboardSnapshotDto,
  NetCheckDto,
} from "@/lib/api"

const VIDEO_MODES: Record<string, string> = {
  protocol: "纯协议直报",
  auto: "自动回退",
  browser: "有头浏览器",
  browser_silent: "静默浏览器",
}

type StatusFilter = "all" | "pending" | "completed"

interface OverviewViewProps {
  snapshot: DashboardSnapshotDto | null
  courseStatus: CourseStatusResultDto | null
  netCheck: NetCheckDto | null
  loadingStatus: boolean
  syncedAt: string | null
  syncError: string | null
  loadingSnapshot: boolean
  onRefreshStatus: () => void
  onQuickStudy: (courseId?: string) => void
  onCancelTask: () => void
  onOpenSettings: () => void
}

export function OverviewView({
  snapshot,
  courseStatus,
  netCheck,
  loadingStatus,
  syncedAt,
  syncError,
  loadingSnapshot,
  onRefreshStatus,
  onQuickStudy,
  onCancelTask,
  onOpenSettings,
}: OverviewViewProps) {
  const [query, setQuery] = useState("")
  const [statusFilter, setStatusFilter] = useState<StatusFilter>("all")

  const filteredCourses = useMemo(() => {
    if (!courseStatus) return []
    const q = query.trim().toLowerCase()
    return courseStatus.courses.filter((c) => {
      if (statusFilter === "completed" && !isComplete(c.statusCode)) return false
      if (statusFilter === "pending" && isComplete(c.statusCode)) return false
      if (!q) return true
      return (
        c.title.toLowerCase().includes(q) ||
        c.courseId.toLowerCase().includes(q) ||
        c.teacher.toLowerCase().includes(q)
      )
    })
  }, [courseStatus, query, statusFilter])

  const { completedCount, allDone, label, unknown } = useMemo(
    () => summarizeProgress(courseStatus),
    [courseStatus]
  )

  const bankTotal = snapshot
    ? snapshot.bank.exam_count +
      snapshot.bank.quiz_by_title +
      snapshot.bank.video_count
    : 0

  const isRunning = snapshot?.task.running ?? false
  const firstLoad = loadingStatus && !courseStatus
  const hasCredentials = snapshot?.auth.saved || snapshot?.auth.useCookies
  const config = snapshot?.config
  const bank = snapshot?.bank

  return (
    <div className="flex flex-col gap-4">
      {/* 紧凑高密度页头（对齐 Survey GT Windows 标题栏） */}
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h1 className="text-xl font-semibold tracking-tight text-foreground">
            学习总览与课程进度
          </h1>
          {courseStatus ? (
            <div
              className="flex flex-wrap items-center gap-2 font-mono text-xs text-muted-foreground tabular-nums"
              aria-live="polite"
            >
              <span className={cn("inline-flex items-center gap-1.5", allDone && "text-signal")}>
                <span className="size-1.5 rounded-full bg-current" />
                已完成 {completedCount}/{courseStatus.courses.length} 门
              </span>
              <span>·</span>
              <span>
                任务点 {courseStatus.sumDone}/{courseStatus.sumTotal}
              </span>
              <span>·</span>
              <span>同步 {courseStatus.elapsedMs} ms</span>
            </div>
          ) : (
            <span className="text-xs text-muted-foreground">
              Plan A · 进程内 Rust 核心 · 单课串行调度
            </span>
          )}
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            size="sm"
            onClick={onRefreshStatus}
            disabled={loadingStatus}
          >
            {loadingStatus ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <RefreshCw data-icon="inline-start" />
            )}
            {loadingStatus ? "正在同步" : "刷新平台进度"}
          </Button>
          {isRunning ? (
            <Button
              type="button"
              variant="destructive"
              size="sm"
              onClick={onCancelTask}
            >
              <Square data-icon="inline-start" />
              停止当前任务
            </Button>
          ) : (
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={() => onQuickStudy()}
            >
              <Play data-icon="inline-start" />
              启动自动学习
            </Button>
          )}
        </div>
      </header>

      {syncError && (
        <Alert variant="destructive">
          <CircleAlert />
          <AlertTitle>
            {courseStatus ? "同步失败，已保留上次课程进度" : "暂时无法同步课程"}
          </AlertTitle>
          <AlertDescription>
            {syncError}
            {courseStatus && syncedAt && <span>上次同步：{syncedAt}</span>}
          </AlertDescription>
        </Alert>
      )}

      {/* 4 枚纯平 6px 指标卡 */}
      <section
        className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4"
        aria-label="核心运行指标"
        aria-busy={loadingSnapshot || loadingStatus}
      >
        <div className="flex flex-col justify-between gap-2 rounded-md border border-border bg-card px-4 py-3.5">
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span>全课任务点完成度</span>
            <BookOpen className="size-3.5 opacity-70" />
          </div>
          {firstLoad ? (
            <Skeleton className="h-7 w-24" />
          ) : (
            <div className="flex items-baseline gap-2">
              <strong
                className={cn(
                  "font-mono text-2xl font-semibold tracking-tight tabular-nums",
                  allDone
                    ? "text-signal"
                    : courseStatus && !unknown && courseStatus.sumTotal > 0
                      ? "text-foreground"
                      : "text-muted-foreground"
                )}
              >
                {label}
              </strong>
              {courseStatus && (
                <span className="font-mono text-xs text-muted-foreground tabular-nums">
                  {courseStatus.sumDone}/{courseStatus.sumTotal}
                </span>
              )}
            </div>
          )}
          <div className="text-xs text-muted-foreground">
            {courseStatus
              ? `共 ${courseStatus.courses.length} 门课程 · 已完成 ${completedCount} 门`
              : "点击上方“刷新平台进度”读取实况"}
          </div>
        </div>

        <div className="flex flex-col justify-between gap-2 rounded-md border border-border bg-card px-4 py-3.5">
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span>本地唯一主库</span>
            <LibraryBig className="size-3.5 opacity-70" />
          </div>
          {loadingSnapshot ? (
            <Skeleton className="h-7 w-24" />
          ) : (
            <div className="flex items-baseline gap-2">
              <strong className="font-mono text-2xl font-semibold tracking-tight text-foreground tabular-nums">
                {bank ? bankTotal.toLocaleString() : "—"}
              </strong>
              <span className="text-xs text-muted-foreground">条收录</span>
            </div>
          )}
          <div className="truncate font-mono text-xs text-muted-foreground tabular-nums">
            {bank
              ? `考试 ${bank.exam_count} · 章节 ${bank.quiz_by_title} · 弹题 ${bank.video_count}`
              : "考试、章节测验与弹题"}
          </div>
        </div>

        <div className="flex flex-col justify-between gap-2 rounded-md border border-border bg-card px-4 py-3.5">
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span>Windows 加密凭据</span>
            <ShieldCheck className="size-3.5 opacity-70" />
          </div>
          {loadingSnapshot ? (
            <Skeleton className="h-7 w-28" />
          ) : (
            <div className="flex items-center gap-2">
              <span
                className={cn(
                  "size-2 shrink-0 rounded-full",
                  hasCredentials ? "bg-signal" : "bg-warning"
                )}
              />
              <strong className="truncate font-mono text-lg font-semibold text-foreground tabular-nums">
                {snapshot?.auth.useCookies
                  ? "Cookies 模式"
                  : snapshot?.auth.saved
                    ? snapshot.auth.maskedUsername
                    : snapshot
                      ? "未保存"
                      : "—"}
              </strong>
            </div>
          )}
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span>目录零明文</span>
            <Button
              type="button"
              variant="link"
              size="xs"
              className="h-auto p-0 text-xs"
              onClick={onOpenSettings}
            >
              {hasCredentials ? "管理" : "配置"}
              <ArrowUpRight data-icon="inline-end" />
            </Button>
          </div>
        </div>

        <div className="flex flex-col justify-between gap-2 rounded-md border border-border bg-card px-4 py-3.5">
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span>{netCheck ? "FlClash 直连状态" : "默认学习策略"}</span>
            {netCheck ? (
              <Radio className="size-3.5 opacity-70" />
            ) : (
              <SlidersHorizontal className="size-3.5 opacity-70" />
            )}
          </div>
          {loadingSnapshot ? (
            <Skeleton className="h-7 w-28" />
          ) : netCheck ? (
            <div className="flex items-baseline gap-2">
              <strong
                className={cn(
                  "font-mono text-2xl font-semibold tracking-tight tabular-nums",
                  netCheck.resolved > 0 ? "text-signal" : "text-warning"
                )}
              >
                {netCheck.resolved}/{netCheck.totalHosts}
              </strong>
              <span className="font-mono text-xs text-muted-foreground tabular-nums">
                {netCheck.totalMs} ms
              </span>
            </div>
          ) : (
            <div className="flex items-baseline gap-2">
              <strong className="font-mono text-2xl font-semibold tracking-tight text-foreground tabular-nums">
                {config ? `${config.jobs} 并发 · ${config.speed.toFixed(1)}×` : "—"}
              </strong>
              <span className="text-xs text-muted-foreground">
                {config ? (VIDEO_MODES[config.videoMode] ?? config.videoMode) : ""}
              </span>
            </div>
          )}
          <div className="flex items-center justify-between text-xs text-muted-foreground">
            <span className="truncate">
              {netCheck
                ? netCheck.nic ?? "AliDNS DoH 直连"
                : config?.autoSequentialUnlock
                  ? "顺序锁自动降并发"
                  : "常规任务调度"}
            </span>
            <Button
              type="button"
              variant="link"
              size="xs"
              className="h-auto p-0 text-xs"
              onClick={onOpenSettings}
            >
              诊断
              <ArrowUpRight data-icon="inline-end" />
            </Button>
          </div>
        </div>
      </section>

      {/* 首屏可见课程进度明细表 */}
      <section
        className="overflow-hidden rounded-md border border-border bg-card"
        aria-labelledby="course-heading"
      >
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-4 py-3">
          <div className="flex flex-wrap items-center gap-3">
            <div className="flex items-baseline gap-2">
              <h2 id="course-heading" className="text-sm font-semibold text-foreground">
                课程进度明细
              </h2>
              {courseStatus && (
                <span
                  className="font-mono text-xs text-muted-foreground tabular-nums"
                  aria-live="polite"
                >
                  {filteredCourses.length} / {courseStatus.courses.length}
                </span>
              )}
            </div>

            {courseStatus && courseStatus.courses.length > 0 && (
              <ToggleGroup
                type="single"
                variant="outline"
                size="sm"
                value={statusFilter}
                onValueChange={(val) => {
                  if (val) setStatusFilter(val as StatusFilter)
                }}
                aria-label="课程完成状态筛选"
              >
                <ToggleGroupItem value="all">全部</ToggleGroupItem>
                <ToggleGroupItem value="pending">未完成</ToggleGroupItem>
                <ToggleGroupItem value="completed">已完成</ToggleGroupItem>
              </ToggleGroup>
            )}
          </div>

          <div className="w-full sm:w-72">
            <InputGroup>
              <InputGroupAddon align="inline-start">
                <Search />
              </InputGroupAddon>
              <InputGroupInput
                value={query}
                onChange={(e) => setQuery(e.target.value)}
                placeholder="筛选课程名称、教师或 ID"
                aria-label="筛选课程列表"
              />
              {query && (
                <InputGroupAddon align="inline-end">
                  <InputGroupButton
                    size="icon-xs"
                    aria-label="清空筛选"
                    onClick={() => setQuery("")}
                  >
                    <X />
                  </InputGroupButton>
                </InputGroupAddon>
              )}
            </InputGroup>
          </div>
        </div>

        {firstLoad ? (
          <div className="flex flex-col gap-3 p-4" role="status" aria-label="正在加载课程">
            {[0, 1, 2, 3, 4].map((i) => (
              <div key={i} className="grid grid-cols-12 items-center gap-3">
                <Skeleton className="col-span-5 h-5" />
                <Skeleton className="col-span-2 h-5" />
                <Skeleton className="col-span-3 h-4" />
                <Skeleton className="col-span-2 h-7" />
              </div>
            ))}
          </div>
        ) : !courseStatus || courseStatus.courses.length === 0 ? (
          <Empty className="border-0 py-14">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <BookOpen />
              </EmptyMedia>
              <EmptyTitle>
                {courseStatus ? "当前账号暂无课程" : "课程列表尚未同步"}
              </EmptyTitle>
              <EmptyDescription>
                {courseStatus
                  ? "请核对当前保存的学习通账号，或稍后重试。"
                  : "刷新仅只读拉取平台进度，不更改任何学习记录。"}
              </EmptyDescription>
            </EmptyHeader>
            <EmptyContent>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={onRefreshStatus}
                disabled={loadingStatus}
              >
                {courseStatus || syncError ? "重新同步" : "立即刷新平台进度"}
                <ArrowRight data-icon="inline-end" />
              </Button>
            </EmptyContent>
          </Empty>
        ) : filteredCourses.length === 0 ? (
          <Empty className="border-0 py-12">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <Search />
              </EmptyMedia>
              <EmptyTitle>没有匹配的课程</EmptyTitle>
              <EmptyDescription>
                调整关键词或切回“全部”状态查看完整列表。
              </EmptyDescription>
            </EmptyHeader>
            <EmptyContent>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => {
                  setQuery("")
                  setStatusFilter("all")
                }}
              >
                重置筛选
              </Button>
            </EmptyContent>
          </Empty>
        ) : (
          <div aria-busy={loadingStatus}>
            <Table aria-label="课程进度明细">
              <TableHeader className="bg-input-surface/60">
                <TableRow className="hover:bg-transparent">
                  <TableHead className="w-10 pl-4 font-mono text-xs text-muted-foreground">
                    #
                  </TableHead>
                  <TableHead className="text-xs text-muted-foreground">课程名称</TableHead>
                  <TableHead className="hidden text-xs text-muted-foreground md:table-cell">
                    课程 ID
                  </TableHead>
                  <TableHead className="hidden text-xs text-muted-foreground lg:table-cell">
                    授课教师
                  </TableHead>
                  <TableHead className="w-[24%] text-xs text-muted-foreground">
                    任务点进度
                  </TableHead>
                  <TableHead className="text-xs text-muted-foreground">状态</TableHead>
                  <TableHead className="pr-4 text-right text-xs text-muted-foreground">
                    操作
                  </TableHead>
                </TableRow>
              </TableHeader>
              <TableBody>
                {filteredCourses.map((row, idx) => {
                  const isDone = isComplete(row.statusCode)
                  const isUnknown = row.statusCode === "UNKNOWN"
                  const noTasks = row.statusCode === "NO_TASKS"
                  return (
                    <TableRow key={`${row.courseId}-${row.clazzId}`}>
                      <TableCell className="pl-4 font-mono text-xs text-muted-foreground tabular-nums">
                        {idx + 1}
                      </TableCell>
                      <TableCell className="font-medium whitespace-normal">
                        <div className="flex flex-col gap-0.5">
                          <span className="text-foreground">{row.title}</span>
                          <span className="font-mono text-xs text-muted-foreground md:hidden">
                            {row.courseId}
                            {row.teacher ? ` · ${row.teacher}` : ""}
                          </span>
                        </div>
                      </TableCell>
                      <TableCell className="hidden font-mono text-xs text-muted-foreground tabular-nums md:table-cell">
                        {row.courseId}
                      </TableCell>
                      <TableCell className="hidden text-sm text-muted-foreground lg:table-cell">
                        {row.teacher || "—"}
                      </TableCell>
                      <TableCell>
                        <div className="flex flex-col gap-1.5">
                          <div className="flex items-center justify-between gap-2 font-mono text-xs tabular-nums">
                            <span className="text-foreground">
                              {isUnknown ? "未获取" : `${row.done}/${row.total}`}
                            </span>
                            <span
                              className={cn(
                                isDone ? "text-signal" : "text-muted-foreground"
                              )}
                            >
                              {coursePercent(row)}
                            </span>
                          </div>
                          <Progress
                            aria-label={`${row.title}完成度`}
                            value={isUnknown || noTasks ? 0 : row.percent}
                            className={cn(
                              isDone ? "text-signal" : "text-primary"
                            )}
                          />
                        </div>
                      </TableCell>
                      <TableCell>
                        <span
                          className={cn(
                            "inline-flex items-center rounded-md border px-2 py-0.5 text-xs font-medium",
                            isDone
                              ? "border-signal/30 bg-signal-tint text-signal"
                              : isUnknown || noTasks
                                ? "border-border bg-secondary text-muted-foreground"
                                : "border-warning/30 bg-warning-tint text-warning"
                          )}
                        >
                          {row.statusZh}
                        </span>
                      </TableCell>
                      <TableCell className="pr-4 text-right">
                        <Button
                          type="button"
                          variant="outline"
                          size="xs"
                          disabled={isRunning}
                          onClick={() => onQuickStudy(row.courseId)}
                        >
                          <Play data-icon="inline-start" />
                          单科学习
                        </Button>
                      </TableCell>
                    </TableRow>
                  )
                })}
              </TableBody>
            </Table>
          </div>
        )}
      </section>
    </div>
  )
}
