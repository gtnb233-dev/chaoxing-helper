import { useEffect, useState } from "react"
import { Play, Square } from "lucide-react"
import { Button } from "@/components/ui/button"
import {
  Card,
  CardContent,
  CardDescription,
  CardFooter,
  CardHeader,
  CardTitle,
} from "@/components/ui/card"
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldGroup,
  FieldLabel,
  FieldSeparator,
} from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select"
import { Spinner } from "@/components/ui/spinner"
import { Switch } from "@/components/ui/switch"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { LogConsole } from "@/components/LogConsole"
import type {
  ConfigSummaryDto,
  LogEntry,
  StudyParams,
  TaskStatePayload,
} from "@/lib/api"

interface StudyViewProps {
  config: ConfigSummaryDto | null
  task: TaskStatePayload
  logs: LogEntry[]
  prefillCourseId: string | null
  onStartStudy: (params: StudyParams) => Promise<void>
  onCancelTask: () => void
  onClearLogs: () => void
}

export function StudyView({
  config,
  task,
  logs,
  prefillCourseId,
  onStartStudy,
  onCancelTask,
  onClearLogs,
}: StudyViewProps) {
  const [courseList, setCourseList] = useState("all")
  const [mode, setMode] = useState("default")
  const [videoMode, setVideoMode] = useState("protocol")
  const [speed, setSpeed] = useState("1.0")
  const [jobs, setJobs] = useState("4")
  const [notopenAction, setNotopenAction] = useState("retry")
  const [autoSign, setAutoSign] = useState(false)
  const [runExamAfter, setRunExamAfter] = useState(true)
  const [addLearningCount, setAddLearningCount] = useState(false)
  const [targetCount, setTargetCount] = useState("30")
  const [proxy, setProxy] = useState("")
  const [submitting, setSubmitting] = useState(false)
  const [syncedFromConfig, setSyncedFromConfig] = useState(false)

  useEffect(() => {
    if (config && !syncedFromConfig) {
      setCourseList(config.courseList || "all")
      setVideoMode(config.videoMode || "protocol")
      setSpeed(String(config.speed || 1.0))
      setJobs(String(config.jobs || 4))
      setNotopenAction(config.notopenAction || "retry")
      setAutoSign(config.autoSign)
      setRunExamAfter(config.examEnabled)
      setAddLearningCount(config.addLearningCount)
      setTargetCount(String(config.targetCount || 30))
      setProxy(config.proxyUrl || "")
      setSyncedFromConfig(true)
    }
  }, [config, syncedFromConfig])

  useEffect(() => {
    if (prefillCourseId) {
      setCourseList(prefillCourseId)
    }
  }, [prefillCourseId])

  const handleModeChange = (nextMode: string) => {
    if (!nextMode) return
    setMode(nextMode)
    if (nextMode === "safe") {
      setSpeed("1.0")
      setJobs("1")
      setVideoMode("auto")
    } else if (nextMode === "fast") {
      setVideoMode("protocol")
      if (Number(jobs) < 4) setJobs("4")
    } else if (config) {
      setSpeed(String(config.speed || 1.0))
      setJobs(String(config.jobs || 4))
      setVideoMode(config.videoMode || "protocol")
    }
  }

  const handleSubmit = async (e: React.FormEvent) => {
    e.preventDefault()
    setSubmitting(true)
    try {
      const parsedSpeed = Math.min(2.0, Math.max(1.0, Number(speed) || 1.0))
      const parsedJobs = Math.min(8, Math.max(1, Math.round(Number(jobs) || 4)))
      const parsedTarget = Math.max(1, Math.round(Number(targetCount) || 30))
      await onStartStudy({
        courseList: courseList.trim() || "all",
        mode,
        videoMode,
        speed: parsedSpeed,
        jobs: parsedJobs,
        notopenAction,
        autoSign,
        runExamAfter,
        addLearningCount,
        targetCount: parsedTarget,
        proxy: proxy.trim() ? proxy.trim() : undefined,
      })
    } finally {
      setSubmitting(false)
    }
  }

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h1 className="text-xl font-semibold tracking-tight text-foreground">
            自动学习引擎
          </h1>
          <span className="text-xs text-muted-foreground">
            进程内 Rust 核心 · 跨课严格单课串行 · 顺序锁自动降并发
          </span>
        </div>
        <span className="font-mono text-xs text-muted-foreground">
          {task.running ? task.message : "空闲待命"}
        </span>
      </header>

      <div className="grid grid-cols-1 items-start gap-4 xl:grid-cols-[minmax(0,1.05fr)_minmax(0,0.95fr)]">
        <Card>
          <form onSubmit={handleSubmit} className="flex flex-col gap-5">
            <CardHeader>
              <CardTitle className="text-base">任务运行参数</CardTitle>
              <CardDescription>
                仅作用于本次学习任务，不覆盖配置文件默认值。
              </CardDescription>
            </CardHeader>

            <CardContent>
              <FieldGroup>
                <Field>
                  <FieldLabel htmlFor="study-course-list">课程范围</FieldLabel>
                  <Input
                    id="study-course-list"
                    value={courseList}
                    onChange={(e) => setCourseList(e.target.value)}
                    placeholder="all 或多个课程 ID（逗号分隔）"
                    className="font-mono"
                  />
                  <FieldDescription>
                    填写 all 表示全部未完成课程。
                  </FieldDescription>
                </Field>

                <Field>
                  <FieldLabel>运行档位预设</FieldLabel>
                  <ToggleGroup
                    type="single"
                    variant="outline"
                    value={mode}
                    onValueChange={handleModeChange}
                    aria-label="运行档位预设"
                    className="w-full flex-wrap"
                  >
                    <ToggleGroupItem value="default" className="flex-1">
                      默认 · Plan A
                    </ToggleGroupItem>
                    <ToggleGroupItem value="safe" className="flex-1">
                      保守 · 单线程
                    </ToggleGroupItem>
                    <ToggleGroupItem value="fast" className="flex-1">
                      极速 · 4 并发
                    </ToggleGroupItem>
                  </ToggleGroup>
                </Field>

                <Field>
                  <FieldLabel>视频播放通道</FieldLabel>
                  <ToggleGroup
                    type="single"
                    variant="outline"
                    value={videoMode}
                    onValueChange={(val) => {
                      if (val) setVideoMode(val)
                    }}
                    aria-label="视频播放通道"
                    className="w-full flex-wrap"
                  >
                    <ToggleGroupItem value="protocol" className="flex-1">
                      纯协议直报
                    </ToggleGroupItem>
                    <ToggleGroupItem value="auto" className="flex-1">
                      自动回退
                    </ToggleGroupItem>
                    <ToggleGroupItem value="browser" className="flex-1">
                      有头浏览器
                    </ToggleGroupItem>
                    <ToggleGroupItem value="browser_silent" className="flex-1">
                      静默浏览器
                    </ToggleGroupItem>
                  </ToggleGroup>
                </Field>

                <div className="grid grid-cols-1 gap-4 sm:grid-cols-3">
                  <Field>
                    <FieldLabel htmlFor="study-speed">视频倍速 (1.0–2.0)</FieldLabel>
                    <Input
                      id="study-speed"
                      type="number"
                      min={1}
                      max={2}
                      step={0.1}
                      value={speed}
                      onChange={(e) => setSpeed(e.target.value)}
                      className="font-mono tabular-nums"
                    />
                  </Field>

                  <Field>
                    <FieldLabel htmlFor="study-jobs">单课并发 (1–8)</FieldLabel>
                    <Input
                      id="study-jobs"
                      type="number"
                      min={1}
                      max={8}
                      step={1}
                      value={jobs}
                      onChange={(e) => setJobs(e.target.value)}
                      className="font-mono tabular-nums"
                    />
                  </Field>

                  <Field>
                    <FieldLabel htmlFor="study-notopen">未开放章节</FieldLabel>
                    <Select value={notopenAction} onValueChange={setNotopenAction}>
                      <SelectTrigger id="study-notopen" className="w-full">
                        <SelectValue placeholder="选择处理策略" />
                      </SelectTrigger>
                      <SelectContent>
                        <SelectGroup>
                          <SelectItem value="retry">回溯重刷前置任务点</SelectItem>
                          <SelectItem value="continue">跳过并继续后续章节</SelectItem>
                          <SelectItem value="ask">停止并等待人工确认</SelectItem>
                        </SelectGroup>
                      </SelectContent>
                    </Select>
                  </Field>
                </div>

                <FieldSeparator>高级选项</FieldSeparator>

                <Field orientation="horizontal">
                  <FieldContent>
                    <FieldLabel htmlFor="sw-run-exam">
                      学完后自动衔接 Plan A 考试
                    </FieldLabel>
                    <FieldDescription>
                      全部课程平台 100% 核对后自动释放锁并启动浏览器考试流程。
                    </FieldDescription>
                  </FieldContent>
                  <Switch
                    id="sw-run-exam"
                    checked={runExamAfter}
                    onCheckedChange={setRunExamAfter}
                  />
                </Field>

                <Field orientation="horizontal">
                  <FieldContent>
                    <FieldLabel htmlFor="sw-auto-sign">课前自动检测签到</FieldLabel>
                    <FieldDescription>
                      扫描课程当前进行中的普通或位置签到任务。
                    </FieldDescription>
                  </FieldContent>
                  <Switch
                    id="sw-auto-sign"
                    checked={autoSign}
                    onCheckedChange={setAutoSign}
                  />
                </Field>

                <Field orientation="horizontal">
                  <FieldContent>
                    <FieldLabel htmlFor="sw-learn-count">补充学习访问次数</FieldLabel>
                    <FieldDescription>
                      按目标次数自动补刷课程页面访问计数。
                    </FieldDescription>
                  </FieldContent>
                  <Switch
                    id="sw-learn-count"
                    checked={addLearningCount}
                    onCheckedChange={setAddLearningCount}
                  />
                </Field>

                {addLearningCount && (
                  <Field>
                    <FieldLabel htmlFor="study-target-count">目标访问次数</FieldLabel>
                    <Input
                      id="study-target-count"
                      type="number"
                      min={1}
                      max={500}
                      value={targetCount}
                      onChange={(e) => setTargetCount(e.target.value)}
                      className="font-mono tabular-nums sm:w-44"
                    />
                  </Field>
                )}

                <Field>
                  <FieldLabel htmlFor="study-proxy">
                    可选自定义代理（留空走物理直连）
                  </FieldLabel>
                  <Input
                    id="study-proxy"
                    value={proxy}
                    onChange={(e) => setProxy(e.target.value)}
                    placeholder="留空默认启用 FlClash 物理网卡直连，如 http://127.0.0.1:7890"
                    className="font-mono"
                  />
                </Field>
              </FieldGroup>
            </CardContent>

            <CardFooter className="flex flex-wrap items-center justify-between gap-3 border-t pt-4">
              <span className="text-xs text-muted-foreground">
                {task.running ? task.message : "配置已就绪，点击右侧按钮启动"}
              </span>
              <div className="flex items-center gap-2">
                {task.running && (
                  <Button
                    type="button"
                    variant="destructive"
                    size="sm"
                    onClick={onCancelTask}
                  >
                    <Square data-icon="inline-start" />
                    立即停止
                  </Button>
                )}
                <Button
                  type="submit"
                  size="sm"
                  disabled={task.running || submitting}
                >
                  {submitting || task.running ? (
                    <Spinner data-icon="inline-start" />
                  ) : (
                    <Play data-icon="inline-start" />
                  )}
                  {task.running ? "任务运行中" : "开始自动学习"}
                </Button>
              </div>
            </CardFooter>
          </form>
        </Card>

        <div className="xl:sticky xl:top-0">
          <LogConsole
            logs={logs}
            onClear={onClearLogs}
            heightClass="h-[580px]"
            title="任务运行日志"
          />
        </div>
      </div>
    </div>
  )
}
