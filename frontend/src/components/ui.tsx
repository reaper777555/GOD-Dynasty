import type { ButtonHTMLAttributes, ReactNode } from "react";
import { Link } from "react-router-dom";
import { cx } from "../lib";
import { siteBrandAssets } from "../siteDesign";
import { Icon, type IconName } from "./icons";

export function Brand({ compact = false, className }: { compact?: boolean; className?: string }) {
  return (
    <Link className={cx("brand", compact && "brand--compact", className)} to="/" aria-label="GOD Dynasty — на главную">
      <img src={siteBrandAssets.mark} alt="" width="52" height="52" />
      <span><strong>GOD</strong><small>Dynasty</small></span>
    </Link>
  );
}

interface ButtonProps extends ButtonHTMLAttributes<HTMLButtonElement> {
  variant?: "primary" | "secondary" | "quiet" | "danger";
  icon?: IconName;
}

export function Button({ variant = "primary", icon, className, children, ...props }: ButtonProps) {
  return (
    <button className={cx("button", `button--${variant}`, className)} {...props}>
      {icon ? <Icon name={icon} width="18" height="18" /> : null}
      <span>{children}</span>
    </button>
  );
}

export function LoadingState({ label = "Загружаем данные" }: { label?: string }) {
  return (
    <div className="state state--loading" role="status">
      <span className="loader" aria-hidden="true" />
      <p>{label}</p>
    </div>
  );
}

export function ErrorState({ message, onRetry }: { message: string; onRetry?: () => void }) {
  return (
    <div className="state state--error" role="alert">
      <strong>Данные не загрузились</strong>
      <p>{message}</p>
      {onRetry ? <Button variant="secondary" icon="refresh" onClick={onRetry}>Повторить</Button> : null}
    </div>
  );
}

export function EmptyState({ title, children, action }: { title: string; children: ReactNode; action?: ReactNode }) {
  return (
    <div className="state state--empty">
      <strong>{title}</strong>
      <p>{children}</p>
      {action}
    </div>
  );
}

export function Notice({ tone = "info", children }: { tone?: "info" | "success" | "error" | "warning"; children: ReactNode }) {
  return <div className={cx("notice", `notice--${tone}`)} role={tone === "error" ? "alert" : "status"}>{children}</div>;
}

export function StatusMark({ label, tone = "neutral" }: { label: string; tone?: "neutral" | "warning" | "success" | "danger" }) {
  return <span className={cx("status-mark", `status-mark--${tone}`)}>{label}</span>;
}

export function Avatar({ name, src, size = "md" }: { name: string; src?: string; size?: "sm" | "md" | "lg" }) {
  if (src) return <img className={cx("avatar", `avatar--${size}`)} src={src} alt="" referrerPolicy="no-referrer" />;
  const initials = name.trim().slice(0, 2).toUpperCase() || "G";
  return <span className={cx("avatar", "avatar--fallback", `avatar--${size}`)} aria-hidden="true">{initials}</span>;
}

export function PageTitle({ title, description, actions }: { title: string; description?: string; actions?: ReactNode }) {
  return (
    <header className="page-title">
      <div>
        <h1>{title}</h1>
        {description ? <p>{description}</p> : null}
      </div>
      {actions ? <div className="page-title__actions">{actions}</div> : null}
    </header>
  );
}

export function Metric({ label, value, note }: { label: string; value: ReactNode; note?: string }) {
  return (
    <div className="metric">
      <span>{label}</span>
      <strong>{value}</strong>
      {note ? <small>{note}</small> : null}
    </div>
  );
}

export function ArrowLink({ to, children }: { to: string; children: ReactNode }) {
  return (
    <Link className="arrow-link" to={to}>
      <span>{children}</span>
      <Icon name="arrow" width="19" height="19" />
    </Link>
  );
}

export function TableScroll({ label, children }: { label: string; children: ReactNode }) {
  return <div className="table-scroll" role="region" aria-label={label} tabIndex={0}>{children}</div>;
}
