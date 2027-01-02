import { useState } from "react"
import {
  AlertTriangle,
  Play,
  RotateCcw,
  Sparkles,
  Square,
} from "lucide-react"
import { Alert, AlertDescription, AlertTitle } from "@/components/ui/alert"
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
  FieldError,
  FieldGroup,
  FieldLabel,
} from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Spinner } from "@/components/ui/spinner"
import { Switch } from "@/components/ui/switch"
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs"
import { LogConsole } from "@/components/LogConsole"
import { cn } from "@/lib/utils"
import type { BridgeParams, LogEntry, TaskStatePayload } from "@/lib/api"

interface ExamViewProps {
  hasPythonBridge: boolean
  task: TaskStatePayload
  logs: LogEntry[]
  onRunBridge: (params: BridgeParams) => Promise<void>
  onCancelTask: () => void
  onClearLogs: () => void
}

export function ExamView({
  hasPythonBridge,
  task,
  logs,
  onRunBridge,
  onCancelTask,
  onClearLogs,
}: ExamViewProps) {
  const [pendingCourse, setPendingCourse] = useState("")
  const [pauseOnLowCover, setPauseOnLowCover] = useState(true)
  const [pendingForceSubmit, setPendingForceSubmit] = useState(false)

  const [retakeCourse, setRetakeCourse] = useState("")
  const [retakeForce, setRetakeForce] = useState(false)
  const [retakeError, setRetakeError] = useState<string | null>(null)

  const [resumeCourse, setResumeCourse] = useState("")
  const [resumeForce, setResumeForce] = useState(false)
  const [resumeError, setResumeError] = useState<string | null>(null)

  const [harvestCourse, setHarvestCourse] = useState("")

  const handlePending = async (e: React.FormEvent) => {
    e.preventDefault()
    const args: string[] = ["pending"]
    if (pendingCourse.trim()) {
      args.push("-l", pendingCourse.trim())
    }
    if (pauseOnLowCover && !pendingForceSubmit) {
      args.push("--pause-on-low-cover")
    }
    if (pendingForceSubmit) {
      args.push("--force-submit")
    }
    await onRunBridge({ action: "exam", args })
  }

  const handleRetake = async (e: React.FormEvent) => {
    e.preventDefault()
    const cid = retakeCourse.trim()
    if (!cid) {
      setRetakeError("安全重考必须指定明确的单个课程 ID")
      return
    }
    setRetakeError(null)
    const args = ["retake", "--course", cid]
    if (retakeForce) args.push("--force-submit")
    await onRunBridge({ action: "exam", args })
  }

  const handleResume = async (e: React.FormEvent) => {
    e.preventDefault()
    const cid = resumeCourse.trim()
    if (!cid) {
      setResumeError("续考交卷必须指定明确的单个课程 ID")
      return
    }
    setResumeError(null)
    const args = ["resume", "--course", cid]
    if (resumeForce) args.push("--force-submit")
    await onRunBridge({ action: "exam", args })
  }

  const handleHarvest = async (e: React.FormEvent) => {
    e.preventDefault()
    const args = ["harvest"]
    if (harvestCourse.trim()) {
      args.push("-l", harvestCourse.trim())
    }
    await onRunBridge({ action: "bank", args })
  }

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h1 className="text-xl font-semibold tracking-tight text-foreground">
            在线考试与查卷收割
          </h1>
          <span className="text-xs text-muted-foreground">
            Plan A 浏览器桥接 · 低覆盖自动暂停护栏
          </span>
        </div>
        <span
          className={cn(
            "inline-flex items-center gap-1.5 text-xs font-medium",
            hasPythonBridge ? "text-signal" : "text-destructive"
          )}
        >
          <span
            className={cn(
              "size-1.5 rounded-full",
              hasPythonBridge ? "bg-signal" : "bg-destructive"
            )}
          />
          {hasPythonBridge ? "便携浏览器桥接就绪" : "未检测到便携 Python 运行环境"}
        </span>
      </header>

      {!hasPythonBridge && (
        <Alert variant="destructive">
          <AlertTriangle />
          <AlertTitle>未检测到便携 Python 浏览器运行环境</AlertTitle>
          <AlertDescription>
            请确认 ChaoxingDesktop.exe 位于包含 runtime\python.exe 与 main.py 的项目根目录下。
          </AlertDescription>
        </Alert>
      )}

      <div className="grid grid-cols-1 items-start gap-4 xl:grid-cols-[minmax(0,1.05fr)_minmax(0,0.95fr)]">
        <Tabs defaultValue="pending" className="gap-4">
          <TabsList className="w-full" aria-label="考试任务类型">
            <TabsTrigger value="pending">待做考试</TabsTrigger>
            <TabsTrigger value="retake">单科重考</TabsTrigger>
            <TabsTrigger value="resume">续考交卷</TabsTrigger>
            <TabsTrigger value="harvest">查卷收割</TabsTrigger>
          </TabsList>

          <TabsContent value="pending">
            <Card>
              <form onSubmit={handlePending} className="flex flex-col gap-5">
                <CardHeader>
                  <CardTitle className="text-base">自动扫描并完成待做考试</CardTitle>
                  <CardDescription>
                    优先匹配本地主库答题；默认开启低覆盖暂停护栏，避免缺题盲交。
                  </CardDescription>
                </CardHeader>
                <CardContent>
                  <FieldGroup>
                    <Field>
                      <FieldLabel htmlFor="exam-pending-course">
                        限定课程 ID（留空扫描全部）
                      </FieldLabel>
                      <Input
                        id="exam-pending-course"
                        value={pendingCourse}
                        onChange={(e) => setPendingCourse(e.target.value)}
                        placeholder="留空扫描全部，或输入课程 ID（逗号分隔）"
                        className="font-mono"
                      />
                    </Field>
                    <Field orientation="horizontal">
                      <FieldContent>
                        <FieldLabel htmlFor="exam-pause-low">
                          低覆盖自动暂停等待补题（推荐）
                        </FieldLabel>
                        <FieldDescription>
                          覆盖率不足时仅保存草稿并将缺题写入 exam_missing.json。
                        </FieldDescription>
                      </FieldContent>
                      <Switch
                        id="exam-pause-low"
                        checked={pauseOnLowCover}
                        disabled={pendingForceSubmit}
                        onCheckedChange={setPauseOnLowCover}
                      />
                    </Field>
                    <Field orientation="horizontal">
                      <FieldContent>
                        <FieldLabel htmlFor="exam-force-submit">
                          强制直接交卷（忽略覆盖率门禁）
                        </FieldLabel>
                        <FieldDescription>
                          开启后即便存在未命中题目也会直接执行提交。
                        </FieldDescription>
                      </FieldContent>
                      <Switch
                        id="exam-force-submit"
                        checked={pendingForceSubmit}
                        onCheckedChange={setPendingForceSubmit}
                      />
                    </Field>
                  </FieldGroup>
                </CardContent>
                <CardFooter className="flex items-center justify-end gap-2 border-t pt-4">
                  {task.running && (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      onClick={onCancelTask}
                    >
                      <Square data-icon="inline-start" />
                      中止当前任务
                    </Button>
                  )}
                  <Button
                    type="submit"
                    size="sm"
                    disabled={!hasPythonBridge || task.running}
                  >
                    {task.running ? (
                      <Spinner data-icon="inline-start" />
                    ) : (
                      <Play data-icon="inline-start" />
                    )}
                    执行待做考试
                  </Button>
                </CardFooter>
              </form>
            </Card>
          </TabsContent>

          <TabsContent value="retake">
            <Card>
              <form onSubmit={handleRetake} className="flex flex-col gap-5">
                <CardHeader>
                  <CardTitle className="text-base">单科安全重考</CardTitle>
                  <CardDescription>
                    对允许重考且历史分数未满的指定课程执行重考，重考前校验本地覆盖率。
                  </CardDescription>
                </CardHeader>
                <CardContent>
                  <FieldGroup>
                    <Field data-invalid={!!retakeError || undefined}>
                      <FieldLabel htmlFor="exam-retake-id">目标课程 ID</FieldLabel>
                      <Input
                        id="exam-retake-id"
                        value={retakeCourse}
                        onChange={(e) => {
                          setRetakeCourse(e.target.value)
                          if (retakeError) setRetakeError(null)
                        }}
                        aria-invalid={!!retakeError || undefined}
                        placeholder="例如 255753034"
                        className="font-mono"
                      />
                      {retakeError && <FieldError>{retakeError}</FieldError>}
                    </Field>
                    <Field orientation="horizontal">
                      <FieldContent>
                        <FieldLabel htmlFor="exam-retake-force">
                          跳过低覆盖检查直接交卷
                        </FieldLabel>
                        <FieldDescription>
                          默认关闭，覆盖不足时保留草稿供补题。
                        </FieldDescription>
                      </FieldContent>
                      <Switch
                        id="exam-retake-force"
                        checked={retakeForce}
                        onCheckedChange={setRetakeForce}
                      />
                    </Field>
                  </FieldGroup>
                </CardContent>
                <CardFooter className="flex items-center justify-end gap-2 border-t pt-4">
                  {task.running && (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      onClick={onCancelTask}
                    >
                      <Square data-icon="inline-start" />
                      中止当前任务
                    </Button>
                  )}
                  <Button
                    type="submit"
                    size="sm"
                    disabled={!hasPythonBridge || task.running}
                  >
                    <RotateCcw data-icon="inline-start" />
                    启动单科重考
                  </Button>
                </CardFooter>
              </form>
            </Card>
          </TabsContent>

          <TabsContent value="resume">
            <Card>
              <form onSubmit={handleResume} className="flex flex-col gap-5">
                <CardHeader>
                  <CardTitle className="text-base">单科续考交卷</CardTitle>
                  <CardDescription>
                    补完 exam_missing.json 或合并外部题库后，恢复未交卷草稿并自动补答交卷。
                  </CardDescription>
                </CardHeader>
                <CardContent>
                  <FieldGroup>
                    <Field data-invalid={!!resumeError || undefined}>
                      <FieldLabel htmlFor="exam-resume-id">目标课程 ID</FieldLabel>
                      <Input
                        id="exam-resume-id"
                        value={resumeCourse}
                        onChange={(e) => {
                          setResumeCourse(e.target.value)
                          if (resumeError) setResumeError(null)
                        }}
                        aria-invalid={!!resumeError || undefined}
                        placeholder="例如 255753034"
                        className="font-mono"
                      />
                      {resumeError && <FieldError>{resumeError}</FieldError>}
                    </Field>
                    <Field orientation="horizontal">
                      <FieldContent>
                        <FieldLabel htmlFor="exam-resume-force">
                          续考后强制提交
                        </FieldLabel>
                        <FieldDescription>
                          补题完成后如仍需忽略少量缺题直接交卷，可开启此项。
                        </FieldDescription>
                      </FieldContent>
                      <Switch
                        id="exam-resume-force"
                        checked={resumeForce}
                        onCheckedChange={setResumeForce}
                      />
                    </Field>
                  </FieldGroup>
                </CardContent>
                <CardFooter className="flex items-center justify-end gap-2 border-t pt-4">
                  {task.running && (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      onClick={onCancelTask}
                    >
                      <Square data-icon="inline-start" />
                      中止当前任务
                    </Button>
                  )}
                  <Button
                    type="submit"
                    size="sm"
                    disabled={!hasPythonBridge || task.running}
                  >
                    <Play data-icon="inline-start" />
                    恢复续考交卷
                  </Button>
                </CardFooter>
              </form>
            </Card>
          </TabsContent>

          <TabsContent value="harvest">
            <Card>
              <form onSubmit={handleHarvest} className="flex flex-col gap-5">
                <CardHeader>
                  <CardTitle className="text-base">历史考卷与测验收割入库</CardTitle>
                  <CardDescription>
                    自动遍历已批阅且开放查卷的历史考卷与章节测验，解析加密字体并回灌本地主库。
                  </CardDescription>
                </CardHeader>
                <CardContent>
                  <FieldGroup>
                    <Field>
                      <FieldLabel htmlFor="exam-harvest-course">
                        限定课程 ID（留空收割全部）
                      </FieldLabel>
                      <Input
                        id="exam-harvest-course"
                        value={harvestCourse}
                        onChange={(e) => setHarvestCourse(e.target.value)}
                        placeholder="留空收割全部已批阅课程"
                        className="font-mono"
                      />
                    </Field>
                  </FieldGroup>
                </CardContent>
                <CardFooter className="flex items-center justify-end gap-2 border-t pt-4">
                  {task.running && (
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      onClick={onCancelTask}
                    >
                      <Square data-icon="inline-start" />
                      中止当前任务
                    </Button>
                  )}
                  <Button
                    type="submit"
                    size="sm"
                    disabled={!hasPythonBridge || task.running}
                  >
                    <Sparkles data-icon="inline-start" />
                    开始收割入库
                  </Button>
                </CardFooter>
              </form>
            </Card>
          </TabsContent>
        </Tabs>

        <div className="xl:sticky xl:top-0">
          <LogConsole
            logs={logs}
            onClear={onClearLogs}
            heightClass="h-[520px]"
            title="考试桥接实时日志"
          />
        </div>
      </div>
    </div>
  )
}
