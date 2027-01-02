import { useState } from "react"
import {
  Database,
  Download,
  FolderInput,
  LibraryBig,
  RefreshCw,
  Search,
  X,
} from "lucide-react"
import { toast } from "sonner"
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
  Empty,
  EmptyContent,
  EmptyDescription,
  EmptyHeader,
  EmptyMedia,
  EmptyTitle,
} from "@/components/ui/empty"
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldError,
  FieldGroup,
  FieldLabel,
} from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import {
  InputGroup,
  InputGroupAddon,
  InputGroupButton,
  InputGroupInput,
} from "@/components/ui/input-group"
import { Skeleton } from "@/components/ui/skeleton"
import { Spinner } from "@/components/ui/spinner"
import { Switch } from "@/components/ui/switch"
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table"
import {
  bankExport,
  bankGetStats,
  bankMerge,
  bankSearch,
  type BankSearchResultDto,
  type BankStats,
  type BridgeParams,
} from "@/lib/api"

interface BankViewProps {
  bank: BankStats | null
  hasPythonBridge: boolean
  taskRunning: boolean
  onBankUpdated: (stats: BankStats) => void
  onRunBridge: (params: BridgeParams) => Promise<void>
}

export function BankView({
  bank,
  hasPythonBridge,
  taskRunning,
  onBankUpdated,
  onRunBridge,
}: BankViewProps) {
  const [keyword, setKeyword] = useState("")
  const [searching, setSearching] = useState(false)
  const [searchResult, setSearchResult] = useState<BankSearchResultDto | null>(null)
  const [refreshingStats, setRefreshingStats] = useState(false)
  const [exporting, setExporting] = useState(false)

  const [mergePath, setMergePath] = useState("")
  const [mergeOverwrite, setMergeOverwrite] = useState(false)
  const [merging, setMerging] = useState(false)
  const [mergeError, setMergeError] = useState<string | null>(null)

  const handleRefreshStats = async () => {
    setRefreshingStats(true)
    try {
      const next = await bankGetStats()
      onBankUpdated(next)
      toast.success("已刷新本地题库统计")
    } catch (e) {
      toast.error(String(e))
    } finally {
      setRefreshingStats(false)
    }
  }

  const handleSearch = async (e: React.FormEvent) => {
    e.preventDefault()
    const kw = keyword.trim()
    if (!kw) {
      toast.error("请输入搜索关键词")
      return
    }
    setSearching(true)
    try {
      const res = await bankSearch(kw, 100)
      setSearchResult(res)
    } catch (err) {
      toast.error(String(err))
    } finally {
      setSearching(false)
    }
  }

  const handleExport = async () => {
    setExporting(true)
    try {
      const next = await bankExport()
      onBankUpdated(next)
      toast.success("已刷新导出 CSV 与 Merged JSON 索引文件")
    } catch (err) {
      toast.error(String(err))
    } finally {
      setExporting(false)
    }
  }

  const handleMerge = async (e: React.FormEvent) => {
    e.preventDefault()
    const cleaned = mergePath.trim()
    if (!cleaned) {
      setMergeError("请填写外部题库目录或 JSON 文件路径")
      return
    }
    setMergeError(null)
    setMerging(true)
    try {
      const res = await bankMerge(cleaned, mergeOverwrite)
      onBankUpdated(res.stats)
      toast.success(
        `合并完成（新增或更新）：考试 ${res.addedExam} / 章节 ${res.addedQuiz} / 弹题 ${res.addedVideo}。新增、更新与跳过明细见日志。`
      )
      setMergePath("")
    } catch (err) {
      setMergeError(String(err))
      toast.error(String(err))
    } finally {
      setMerging(false)
    }
  }

  const handleHarvest = async () => {
    await onRunBridge({ action: "bank", args: ["harvest"] })
  }

  return (
    <div className="flex flex-col gap-4">
      {/* 紧凑页头与主库路径 */}
      <header className="flex flex-wrap items-center justify-between gap-3">
        <div className="flex min-w-0 flex-wrap items-baseline gap-x-3 gap-y-1">
          <h1 className="text-xl font-semibold tracking-tight text-foreground">
            本地题库中心
          </h1>
          <span
            className="truncate font-mono text-xs text-muted-foreground"
            title={bank?.bank_dir}
          >
            {bank?.bank_dir ?? "本地题库目录暂不可用"}
          </span>
        </div>

        <div className="flex flex-wrap items-center gap-2">
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={handleRefreshStats}
            disabled={refreshingStats}
          >
            {refreshingStats ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <RefreshCw data-icon="inline-start" />
            )}
            刷新统计
          </Button>
          <Button
            type="button"
            variant="outline"
            size="sm"
            onClick={handleExport}
            disabled={exporting}
          >
            {exporting ? (
              <Spinner data-icon="inline-start" />
            ) : (
              <Download data-icon="inline-start" />
            )}
            导出 CSV / JSON
          </Button>
          <Button
            type="button"
            size="sm"
            onClick={handleHarvest}
            disabled={!hasPythonBridge || taskRunning}
          >
            <LibraryBig data-icon="inline-start" />
            在线查卷入库
          </Button>
        </div>
      </header>

      {/* 4 枚纯平指标卡 */}
      <section
        className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4"
        aria-live="polite"
        aria-busy={refreshingStats}
      >
        <div className="flex flex-col gap-1 rounded-md border border-border bg-card px-4 py-3.5">
          <span className="text-xs text-muted-foreground">考试题库</span>
          <strong className="font-mono text-2xl font-semibold text-foreground tabular-nums">
            {bank ? bank.exam_count.toLocaleString() : "—"}
          </strong>
          <span className="font-mono text-xs text-muted-foreground">
            exam_answers.json
          </span>
        </div>

        <div className="flex flex-col gap-1 rounded-md border border-border bg-card px-4 py-3.5">
          <span className="text-xs text-muted-foreground">章节题干 / ID</span>
          <strong className="font-mono text-2xl font-semibold text-foreground tabular-nums">
            {bank
              ? `${bank.quiz_by_title.toLocaleString()} / ${bank.quiz_by_id.toLocaleString()}`
              : "—"}
          </strong>
          <span className="font-mono text-xs text-muted-foreground">
            quiz_answers.json
          </span>
        </div>

        <div className="flex flex-col gap-1 rounded-md border border-border bg-card px-4 py-3.5">
          <span className="text-xs text-muted-foreground">视频弹题</span>
          <strong className="font-mono text-2xl font-semibold text-foreground tabular-nums">
            {bank ? bank.video_count.toLocaleString() : "—"}
          </strong>
          <span className="font-mono text-xs text-muted-foreground">
            answers.json
          </span>
        </div>

        <div className="flex flex-col gap-1 rounded-md border border-border bg-card px-4 py-3.5">
          <span className="text-xs text-muted-foreground">待补缺题</span>
          <strong className="font-mono text-2xl font-semibold text-warning tabular-nums">
            {bank ? bank.missing_count.toLocaleString() : "—"}
          </strong>
          <span className="font-mono text-xs text-muted-foreground">
            exam_missing.json
          </span>
        </div>
      </section>

      {/* 关键词全库检索面板 */}
      <section className="overflow-hidden rounded-md border border-border bg-card">
        <div className="flex flex-wrap items-center justify-between gap-3 border-b border-border px-4 py-3">
          <div className="flex items-baseline gap-2.5">
            <h2 className="text-sm font-semibold text-foreground">题库全文检索</h2>
            <span className="text-xs text-muted-foreground">
              {searchResult
                ? `命中 ${searchResult.totalHits} 条${searchResult.totalHits > searchResult.hits.length ? `（展示前 ${searchResult.hits.length} 条）` : ""}`
                : "覆盖考试、章节与弹题，纯本地离线检索"}
            </span>
          </div>

          <form
            onSubmit={handleSearch}
            role="search"
            className="w-full sm:w-96"
          >
            <InputGroup>
              <InputGroupAddon align="inline-start">
                <Search />
              </InputGroupAddon>
              <InputGroupInput
                value={keyword}
                onChange={(e) => setKeyword(e.target.value)}
                placeholder="输入题干或答案关键词"
                aria-label="题库搜索关键词"
              />
              <InputGroupAddon align="inline-end">
                {keyword && (
                  <InputGroupButton
                    size="icon-xs"
                    aria-label="清空关键词"
                    onClick={() => {
                      setKeyword("")
                      setSearchResult(null)
                    }}
                  >
                    <X />
                  </InputGroupButton>
                )}
                <InputGroupButton
                  type="submit"
                  variant="secondary"
                  size="xs"
                  disabled={searching}
                >
                  {searching ? <Spinner aria-label="检索中" /> : "搜索"}
                </InputGroupButton>
              </InputGroupAddon>
            </InputGroup>
          </form>
        </div>

        {searching ? (
          <div className="flex flex-col gap-3 p-4" role="status" aria-label="检索本地题库">
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-8 w-full" />
            <Skeleton className="h-8 w-full" />
          </div>
        ) : !searchResult ? (
          <Empty className="border-0 py-12">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <Database />
              </EmptyMedia>
              <EmptyTitle>输入关键词离线查题</EmptyTitle>
              <EmptyDescription>
                仅在本地主库检索，最多返回前 100 条匹配记录。
              </EmptyDescription>
            </EmptyHeader>
          </Empty>
        ) : searchResult.hits.length === 0 ? (
          <Empty className="border-0 py-12">
            <EmptyHeader>
              <EmptyMedia variant="icon">
                <Search />
              </EmptyMedia>
              <EmptyTitle>未命中任何题目</EmptyTitle>
              <EmptyDescription>
                本地主库暂未收录包含 “{keyword}” 的题干或答案。
              </EmptyDescription>
            </EmptyHeader>
            <EmptyContent>
              <Button
                type="button"
                variant="outline"
                size="sm"
                onClick={() => {
                  setKeyword("")
                  setSearchResult(null)
                }}
              >
                重置搜索
              </Button>
            </EmptyContent>
          </Empty>
        ) : (
          <Table>
            <TableHeader className="bg-input-surface/60">
              <TableRow className="hover:bg-transparent">
                <TableHead className="w-32 pl-4 text-xs text-muted-foreground">
                  来源
                </TableHead>
                <TableHead className="text-xs text-muted-foreground">
                  题干 / 标识
                </TableHead>
                <TableHead className="w-72 pr-4 text-xs text-muted-foreground">
                  标准答案
                </TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {searchResult.hits.map((hit, idx) => (
                <TableRow key={`${hit.source}-${idx}`}>
                  <TableCell className="pl-4 align-top font-mono text-xs text-muted-foreground">
                    {hit.source}
                  </TableCell>
                  <TableCell className="max-w-xl align-top whitespace-normal break-words text-sm text-foreground">
                    {hit.key}
                  </TableCell>
                  <TableCell className="pr-4 align-top whitespace-normal break-words text-sm font-medium text-signal">
                    {hit.answer}
                  </TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        )}
      </section>

      {/* 外部题库合并 */}
      <Card>
        <form onSubmit={handleMerge} className="flex flex-col gap-5">
          <CardHeader>
            <CardTitle className="text-base">合并外部题库</CardTitle>
            <CardDescription>
              支持包含 exam_answers.json / quiz_answers.json / answers.json 的目录或单个 JSON 文件，按题干自动去重。
            </CardDescription>
          </CardHeader>
          <CardContent>
            <FieldGroup>
              <Field data-invalid={!!mergeError || undefined}>
                <FieldLabel htmlFor="bank-merge-path">外部题库路径</FieldLabel>
                <Input
                  id="bank-merge-path"
                  value={mergePath}
                  onChange={(e) => {
                    setMergePath(e.target.value)
                    if (mergeError) setMergeError(null)
                  }}
                  aria-invalid={!!mergeError || undefined}
                  placeholder="例如 E:\Backup\extra-bank 或 D:\Downloads\exam_answers.json"
                  className="font-mono"
                />
                {mergeError && <FieldError>{mergeError}</FieldError>}
              </Field>
              <Field orientation="horizontal">
                <FieldContent>
                  <FieldLabel htmlFor="bank-merge-overwrite">
                    允许覆盖已有同名题干答案
                  </FieldLabel>
                  <FieldDescription>
                    默认关闭，仅增补缺失题目以保护已验证主库答案。
                  </FieldDescription>
                </FieldContent>
                <Switch
                  id="bank-merge-overwrite"
                  checked={mergeOverwrite}
                  onCheckedChange={setMergeOverwrite}
                />
              </Field>
            </FieldGroup>
          </CardContent>
          <CardFooter className="flex justify-end border-t pt-4">
            <Button type="submit" size="sm" disabled={merging}>
              {merging ? (
                <Spinner data-icon="inline-start" />
              ) : (
                <FolderInput data-icon="inline-start" />
              )}
              合并至本地主库
            </Button>
          </CardFooter>
        </form>
      </Card>
    </div>
  )
}
