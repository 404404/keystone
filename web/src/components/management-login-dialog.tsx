import { useState, type FormEvent } from "react"

import { Button } from "@/components/ui/button"
import { Input } from "@/components/ui/input"
import { Sheet, SheetContent, SheetDescription, SheetHeader, SheetTitle } from "@/components/ui/sheet"
import { useI18n } from "@/lib/i18n"

export function ManagementLoginDialog({ open, onOpenChange, configured, authenticated, onLogin, onLogout, error }: {
  open: boolean
  onOpenChange: (open: boolean) => void
  configured: boolean
  authenticated: boolean
  onLogin: (password: string) => Promise<void>
  onLogout: () => Promise<void>
  error: string
}) {
  const { t } = useI18n()
  const [password, setPassword] = useState("")
  const [busy, setBusy] = useState(false)

  async function submit(event: FormEvent<HTMLFormElement>) {
    event.preventDefault()
    if (!password || busy) return
    setBusy(true)
    try {
      await onLogin(password)
      setPassword("")
      onOpenChange(false)
    } catch {
      // The parent displays a generic, non-secret authentication error.
    } finally {
      setBusy(false)
    }
  }

  return (
    <Sheet open={open} onOpenChange={onOpenChange}>
      <SheetContent side="right" className="w-full sm:max-w-md">
        <SheetHeader>
          <SheetTitle>{t("Dashboard management")}</SheetTitle>
          <SheetDescription>{t("Configuration changes require HTTPS, a signed-in session, same-origin requests and CSRF validation.")}</SheetDescription>
        </SheetHeader>
        <div className="space-y-4 px-4 pb-4">
          {authenticated ? (
            <>
              <p className="text-sm text-muted-foreground">{t("You are signed in. The session expires after eight hours.")}</p>
              {error && <p role="alert" className="text-xs text-destructive">{t(error)}</p>}
              <Button
                type="button"
                variant="outline"
                onClick={() => void onLogout().then(() => onOpenChange(false)).catch(() => undefined)}
              >
                {t("Sign out")}
              </Button>
            </>
          ) : configured ? (
            <form className="space-y-3" onSubmit={(event) => void submit(event)}>
              <label className="block space-y-1 text-sm">
                <span>{t("Management password")}</span>
                <Input type="password" autoComplete="current-password" value={password} onChange={(event) => setPassword(event.target.value)} />
              </label>
              {error && <p role="alert" className="text-xs text-destructive">{t(error)}</p>}
              <Button type="submit" disabled={!password || busy}>{busy ? t("Signing in…") : t("Sign in")}</Button>
            </form>
          ) : (
            <p className="text-sm text-muted-foreground">{t("Management is disabled until WEB_MANAGEMENT_PASSWORD is configured.")}</p>
          )}
        </div>
      </SheetContent>
    </Sheet>
  )
}
