import type { CourseStatusResultDto, CourseStatusRowDto } from "@/lib/api"

export function isComplete(code: string) {
  return code === "COMPLETED" || code === "DONE"
}

export function coursePercent(row: CourseStatusRowDto) {
  if (row.statusCode === "UNKNOWN" || row.statusCode === "NO_TASKS" || !row.total) return "—"
  return `${row.percent.toFixed(1)}%`
}

export function summarizeProgress(status: CourseStatusResultDto | null) {
  const rows = status?.courses ?? []
  const completedCount = rows.filter((c) => isComplete(c.statusCode)).length
  const unknown = rows.some((c) => c.statusCode === "UNKNOWN")
  const allDone = rows.length > 0 && completedCount === rows.length && status?.exitCode === 0 &&
    rows.every((row) => row.total > 0 && row.done >= row.total) &&
    Number.isSafeInteger(status.sumDone) && Number.isSafeInteger(status.sumTotal) &&
    status.sumTotal > 0 && status.sumDone >= status.sumTotal
  let label = "待同步"
  if (status) {
    if (unknown) label = "部分未获取"
    else if (!rows.length) label = "暂无课程"
    else if (!status.sumTotal) label = "暂无任务"
    else if (![status.sumDone, status.sumTotal].every(Number.isSafeInteger)) label = "数据异常"
    else {
      // Match native integer truncation. A display string never determines completion.
      const tenths = (BigInt(status.sumDone) * 1000n) / BigInt(status.sumTotal)
      label = `${(Number(tenths) / 10).toFixed(1)}%`
    }
  }
  return { completedCount, allDone, label, unknown }
}
