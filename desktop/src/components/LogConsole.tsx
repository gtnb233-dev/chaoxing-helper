import { useEffect, useMemo, useRef, useState } from "react"
import { ArrowDownToLine, Terminal, Trash2 } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  Empty,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import { ScrollArea } from "@/components/ui/scroll-area"
import { Separator } from "@/components/ui/separator"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { cn } from "@/lib/utils"
import type { LogEntry } from "@/lib/api"

interface LogConsoleProps {
  logs: LogEntry[]
  onClear: () => void
  className?: string
  heightClass?: string
  title?: string
}

type LevelFilter = "ALL" | "INFO" | "WARN" | "ERROR"

export function LogConsole({
  logs,
  onClear,
  className,
  heightClass = "h-80",
  title = "实时运行日志",
}: LogConsoleProps) {
  const [levelFilter, setLevelFilter] = useState<LevelFilter>("ALL")
  const [autoFollow, setAutoFollow] = useState(true)
  const bottomRef = useRef<HTMLDivElement | null>(null)

  const filtered = useMemo(() => {
    if (levelFilter === "ALL") return logs
    return logs.filter((item) => item.level.toUpperCase() === levelFilter)
  }, [logs, levelFilter])

  useEffect(() => {
    const viewport = bottomRef.current?.closest(
      '[data-slot="scroll-area-viewport"]'
    )
    if (autoFollow && viewport) {
      viewport.scrollTop = viewport.scrollHeight
    }
  }, [filtered, autoFollow])

  return (
    <div
      className={cn(
        "flex min-w-0 flex-col overflow-hidden rounded-md border border-border bg-card",
        className
      )}
    >
      <div className="flex flex-wrap items-center justify-between gap-2 px-3.5 py-2.5">
        <div className="flex min-w-0 items-center gap-2">
          <Terminal className="size-4 shrink-0 text-signal" />
          <span className="truncate text-sm font-semibold text-foreground">
            {title}
          </span>
          <span className="rounded-xs border border-border bg-input-surface px-1.5 py-0.5 font-mono text-[11px] leading-none text-muted-foreground tabular-nums">
            {filtered.length}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-1.5">
          <ToggleGroup
            type="single"
            variant="outline"
            size="sm"
            aria-label="日志级别筛选"
            value={levelFilter}
            onValueChange={(val) => {
              if (val) setLevelFilter(val as LevelFilter)
            }}
          >
            <ToggleGroupItem value="ALL" className="h-7 px-2 text-xs">
              全部
            </ToggleGroupItem>
            <ToggleGroupItem value="INFO" className="h-7 px-2 text-xs">
              信息
            </ToggleGroupItem>
            <ToggleGroupItem value="WARN" className="h-7 px-2 text-xs">
              预警
            </ToggleGroupItem>
            <ToggleGroupItem value="ERROR" className="h-7 px-2 text-xs">
              错误
            </ToggleGroupItem>
          </ToggleGroup>

          <Button
            type="button"
            aria-pressed={autoFollow}
            variant={autoFollow ? "secondary" : "outline"}
            size="xs"
            className="h-7"
            onClick={() => setAutoFollow((v) => !v)}
          >
            <ArrowDownToLine data-icon="inline-start" />
            {autoFollow ? "跟随" : "暂停"}
          </Button>

          <Button
            type="button"
            variant="ghost"
            size="xs"
            className="h-7"
            onClick={onClear}
            disabled={logs.length === 0}
          >
            <Trash2 data-icon="inline-start" />
            清空
          </Button>
        </div>
      </div>

      <Separator />

      <ScrollArea className={cn("w-full bg-background", heightClass)}>
        {filtered.length === 0 ? (
          <Empty className="border-0 py-12">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <Terminal />
              </EmptyMedia>
              <EmptyTitle>
                {logs.length ? "当前级别无匹配日志" : "暂无运行输出"}
              </EmptyTitle>
              <EmptyDescription>
                {logs.length
                  ? "切换其他日志级别或恢复“全部”查看完整记录。"
                  : "刷新进度或启动任务后，实时日志会在此滚动显示。"}
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        ) : (
          <div className="flex flex-col divide-y divide-border/50 p-2 font-mono text-xs leading-relaxed">
            {filtered.map((entry, idx) => {
              const lvl = entry.level.toUpperCase()
              return (
                <div
                  key={`${entry.ts}-${idx}`}
                  className="flex items-start gap-2.5 px-2 py-1 hover:bg-card/70"
                >
                  <span className="shrink-0 text-muted-foreground tabular-nums">
                    {entry.ts}
                  </span>
                  <span
                    className={cn(
                      "w-11 shrink-0 font-semibold",
                      lvl === "ERROR" && "text-destructive",
                      lvl === "WARN" && "text-warning",
                      lvl === "INFO" && "text-signal",
                      lvl === "DEBUG" && "text-muted-foreground"
                    )}
                  >
                    {lvl}
                  </span>
                  <span className="min-w-0 flex-1 whitespace-pre-wrap break-words text-foreground">
                    {entry.message}
                  </span>
                </div>
              )
            })}
            <div ref={bottomRef} />
          </div>
        )}
      </ScrollArea>
    </div>
  )
}
