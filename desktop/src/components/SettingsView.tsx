import { useState } from "react"
import { useTheme } from "next-themes"
import {
  KeyRound,
  Moon,
  Network,
  Sun,
  Trash2,
  Wifi,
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
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
  DialogTrigger,
} from "@/components/ui/dialog"
import {
  Field,
  FieldContent,
  FieldDescription,
  FieldError,
  FieldGroup,
  FieldLabel,
} from "@/components/ui/field"
import { Input } from "@/components/ui/input"
import { Separator } from "@/components/ui/separator"
import { Spinner } from "@/components/ui/spinner"
import { ToggleGroup, ToggleGroupItem } from "@/components/ui/toggle-group"
import { cn } from "@/lib/utils"
import {
  authClear,
  authSave,
  type AuthStatusDto,
  type DashboardSnapshotDto,
  type NetCheckDto,
} from "@/lib/api"

interface SettingsViewProps {
  snapshot: DashboardSnapshotDto | null
  netCheck: NetCheckDto | null
  checkingNet: boolean
  onRunNetCheck: () => Promise<void>
  onAuthUpdated: (auth: AuthStatusDto) => void
}

export function SettingsView({
  snapshot,
  netCheck,
  checkingNet,
  onRunNetCheck,
  onAuthUpdated,
}: SettingsViewProps) {
  const { theme, setTheme } = useTheme()

  const [credOpen, setCredOpen] = useState(false)
  const [clearOpen, setClearOpen] = useState(false)
  const [username, setUsername] = useState("")
  const [password, setPassword] = useState("")
  const [credError, setCredError] = useState<string | null>(null)
  const [savingCred, setSavingCred] = useState(false)
  const [clearingCred, setClearingCred] = useState(false)

  const handleSaveCred = async (e: React.FormEvent) => {
    e.preventDefault()
    if (!username.trim() || !password) {
      setCredError("学习通账号与密码均不能为空")
      return
    }
    setCredError(null)
    setSavingCred(true)
    try {
      const next = await authSave(username.trim(), password)
      if (!next.saved) throw new Error("保存后未能确认新的账号凭据")
      onAuthUpdated(next)
      setPassword("")
      setUsername("")
      setCredOpen(false)
      toast.success("已加密保存至 Windows 凭据管理器（目录零明文）")
    } catch (err) {
      setCredError(String(err))
    } finally {
      setSavingCred(false)
    }
  }

  const handleClearCred = async () => {
    setClearingCred(true)
    try {
      const next = await authClear()
      if (next.saved) throw new Error("凭据仍然存在，清除未完成")
      onAuthUpdated(next)
      setClearOpen(false)
      toast.success("已清除已保存的 Windows 凭据")
    } catch (err) {
      toast.error(String(err))
    } finally {
      setClearingCred(false)
    }
  }

  const auth = snapshot?.auth

  return (
    <div className="flex flex-col gap-4">
      <header className="flex flex-wrap items-baseline justify-between gap-2">
        <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
          <h1 className="text-xl font-semibold tracking-tight text-foreground">
            凭据管理与网络直连
          </h1>
          <span className="text-xs text-muted-foreground">
            Windows 凭据库加密托管 · FlClash 物理网卡直连 · Graphite 外观
          </span>
        </div>
      </header>

      <div className="grid grid-cols-1 gap-4 lg:grid-cols-2">
        {/* Windows 加密凭据 */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <KeyRound className="size-4 text-signal" />
              Windows 账号凭据
            </CardTitle>
            <CardDescription>
              账号密码由 Windows 凭据管理器加密保存，项目目录零明文。
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3 text-sm">
            <div className="flex items-center justify-between gap-4">
              <span className="text-muted-foreground">当前状态</span>
              <div className="flex items-center gap-2">
                <span
                  className={cn(
                    "size-2 rounded-full",
                    auth?.saved || auth?.useCookies ? "bg-signal" : "bg-warning"
                  )}
                />
                <span className="font-medium text-foreground">
                  {auth?.useCookies
                    ? "Cookies 登录模式"
                    : auth?.saved
                      ? `已加密保存（${auth.maskedUsername}）`
                      : "尚未保存账号凭据"}
                </span>
              </div>
            </div>
            <Separator />
            <div className="flex items-center justify-between gap-4">
              <span className="text-muted-foreground">凭据目标键</span>
              <span className="truncate font-mono text-xs text-foreground">
                {auth?.targetName ?? "—"}
              </span>
            </div>
            <Separator />
            <div className="flex items-center justify-between gap-4">
              <span className="text-muted-foreground">当前设备档案</span>
              <span className="font-mono text-xs text-foreground">
                {auth?.profile || "default"}
              </span>
            </div>
          </CardContent>
          <CardFooter className="mt-auto flex flex-wrap items-center justify-end gap-2 border-t pt-4">
            {auth?.saved && (
              <Dialog open={clearOpen} onOpenChange={setClearOpen}>
                <DialogTrigger asChild>
                  <Button type="button" variant="outline" size="sm">
                    <Trash2 data-icon="inline-start" />
                    清除凭据
                  </Button>
                </DialogTrigger>
                <DialogContent>
                  <DialogHeader>
                    <DialogTitle>确认清除已保存的加密凭据？</DialogTitle>
                    <DialogDescription>
                      将从 Windows 凭据管理器移除 {auth.targetName}，清除后下次运行前需重新录入。
                    </DialogDescription>
                  </DialogHeader>
                  <DialogFooter>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => setClearOpen(false)}
                    >
                      取消
                    </Button>
                    <Button
                      type="button"
                      variant="destructive"
                      size="sm"
                      disabled={clearingCred}
                      onClick={handleClearCred}
                    >
                      {clearingCred && <Spinner data-icon="inline-start" />}
                      确认清除
                    </Button>
                  </DialogFooter>
                </DialogContent>
              </Dialog>
            )}

            <Dialog open={credOpen} onOpenChange={setCredOpen}>
              <DialogTrigger asChild>
                <Button
                  type="button"
                  size="sm"
                  disabled={auth ? !auth.supported : false}
                >
                  <KeyRound data-icon="inline-start" />
                  {auth?.saved ? "更新加密凭据" : "保存加密凭据"}
                </Button>
              </DialogTrigger>
              <DialogContent>
                <form onSubmit={handleSaveCred} className="flex flex-col gap-5">
                  <DialogHeader>
                    <DialogTitle>写入 Windows 凭据管理器</DialogTitle>
                    <DialogDescription>
                      账密直接写入当前 Windows 用户凭据库，绝不写入配置文件或日志。
                    </DialogDescription>
                  </DialogHeader>
                  <FieldGroup>
                    <Field data-invalid={!!credError || undefined}>
                      <FieldLabel htmlFor="cred-user">学习通手机号 / 账号</FieldLabel>
                      <Input
                        id="cred-user"
                        value={username}
                        onChange={(e) => {
                          setUsername(e.target.value)
                          if (credError) setCredError(null)
                        }}
                        aria-invalid={!!credError || undefined}
                        placeholder="请输入学习通登录账号"
                        autoComplete="username"
                      />
                    </Field>
                    <Field data-invalid={!!credError || undefined}>
                      <FieldLabel htmlFor="cred-pass">登录密码</FieldLabel>
                      <Input
                        id="cred-pass"
                        type="password"
                        value={password}
                        onChange={(e) => {
                          setPassword(e.target.value)
                          if (credError) setCredError(null)
                        }}
                        aria-invalid={!!credError || undefined}
                        placeholder="支持包含空格与特殊字符的密码"
                        autoComplete="current-password"
                      />
                      {credError && <FieldError>{credError}</FieldError>}
                    </Field>
                  </FieldGroup>
                  <DialogFooter>
                    <Button
                      type="button"
                      variant="outline"
                      size="sm"
                      onClick={() => setCredOpen(false)}
                    >
                      取消
                    </Button>
                    <Button type="submit" size="sm" disabled={savingCred}>
                      {savingCred && <Spinner data-icon="inline-start" />}
                      加密保存
                    </Button>
                  </DialogFooter>
                </form>
              </DialogContent>
            </Dialog>
          </CardFooter>
        </Card>

        {/* FlClash 直连诊断 */}
        <Card>
          <CardHeader>
            <CardTitle className="flex items-center gap-2 text-base">
              <Network className="size-4 text-primary" />
              FlClash 直连诊断
            </CardTitle>
            <CardDescription>
              检测物理网卡 IPv4 绑定与 AliDNS DoH 学习通域名解析连通性。
            </CardDescription>
          </CardHeader>
          <CardContent className="flex flex-col gap-3 text-sm">
            <div className="flex items-center justify-between gap-4">
              <span className="text-muted-foreground">系统 Fake-IP 检测</span>
              <span className="font-mono text-xs text-foreground">
                {netCheck
                  ? netCheck.fakeIp
                    ? "已检出（自动启用物理直连）"
                    : "常规网络"
                  : "尚未检测"}
              </span>
            </div>
            <Separator />
            <div className="flex items-center justify-between gap-4">
              <span className="text-muted-foreground">物理网卡 IPv4</span>
              <span className="font-mono text-xs text-foreground tabular-nums">
                {netCheck
                  ? `${netCheck.nic ?? "未绑定"}（${netCheck.nicMs} ms）`
                  : "—"}
              </span>
            </div>
            <Separator />
            <div className="flex items-center justify-between gap-4">
              <span className="text-muted-foreground">AliDNS DoH 解析命中</span>
              <span
                className={cn(
                  "font-mono text-xs font-semibold tabular-nums",
                  netCheck && netCheck.resolved > 0
                    ? "text-signal"
                    : "text-foreground"
                )}
              >
                {netCheck
                  ? `${netCheck.resolved} / ${netCheck.totalHosts} 域名（${netCheck.totalMs} ms）`
                  : "—"}
              </span>
            </div>
          </CardContent>
          <CardFooter className="mt-auto flex justify-end border-t pt-4">
            <Button
              type="button"
              variant="outline"
              size="sm"
              onClick={onRunNetCheck}
              disabled={checkingNet}
            >
              {checkingNet ? (
                <Spinner data-icon="inline-start" />
              ) : (
                <Wifi data-icon="inline-start" />
              )}
              运行直连诊断
            </Button>
          </CardFooter>
        </Card>
      </div>

      {/* 外观与工作区环境 */}
      <Card>
        <CardHeader>
          <CardTitle className="text-base">外观主题与运行环境</CardTitle>
          <CardDescription>
            Graphite 石墨深色与 Paper-White 纸白浅色均采用 6px 纯平无阴影控件规范。
          </CardDescription>
        </CardHeader>
        <CardContent>
          <FieldGroup>
            <Field orientation="horizontal">
              <FieldContent>
                <FieldLabel>界面配色方案</FieldLabel>
                <FieldDescription>
                  也可通过顶栏右侧主题按钮或 Ctrl+K 快速切换。
                </FieldDescription>
              </FieldContent>
              <ToggleGroup
                type="single"
                variant="outline"
                size="sm"
                aria-label="界面配色方案"
                value={theme === "light" ? "light" : "dark"}
                onValueChange={(val) => {
                  if (val) setTheme(val)
                }}
              >
                <ToggleGroupItem value="dark">
                  <Moon data-icon="inline-start" />
                  墨黑 Graphite
                </ToggleGroupItem>
                <ToggleGroupItem value="light">
                  <Sun data-icon="inline-start" />
                  纸白 Paper
                </ToggleGroupItem>
              </ToggleGroup>
            </Field>

            <Separator />

            <div className="grid grid-cols-1 gap-4 text-sm md:grid-cols-2">
              <div className="flex min-w-0 flex-col gap-1">
                <span className="text-xs text-muted-foreground">项目工作根目录</span>
                <span className="font-mono text-xs break-all text-foreground">
                  {snapshot?.projectRoot ?? "—"}
                </span>
              </div>
              <div className="flex min-w-0 flex-col gap-1">
                <span className="text-xs text-muted-foreground">加载配置文件</span>
                <span className="font-mono text-xs break-all text-foreground">
                  {snapshot?.configPath ?? "—"}
                </span>
              </div>
              <div className="flex min-w-0 flex-col gap-1">
                <span className="text-xs text-muted-foreground">本地唯一主库目录</span>
                <span className="font-mono text-xs break-all text-foreground">
                  {snapshot?.bank.bank_dir ?? "—"}
                </span>
              </div>
              <div className="flex min-w-0 flex-col gap-1">
                <span className="text-xs text-muted-foreground">桌面内核与桥接</span>
                <span className="font-mono text-xs text-foreground">
                  cx-native 进程内核心 ·{" "}
                  {snapshot?.hasPythonBridge
                    ? "Plan A 浏览器桥接已就绪"
                    : "无便携 Python 桥接"}
                </span>
              </div>
            </div>
          </FieldGroup>
        </CardContent>
      </Card>
    </div>
  )
}
