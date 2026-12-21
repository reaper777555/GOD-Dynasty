import type { ApplicationStatus } from "./types";

export const cx = (...parts: Array<string | false | null | undefined>) =>
  parts.filter(Boolean).join(" ");

export const formatNumber = (value: number) =>
  new Intl.NumberFormat("ru-RU").format(value);

export const formatDate = (value: string | null | undefined, withTime = false) => {
  if (!value) return "—";
  const date = new Date(value);
  if (Number.isNaN(date.getTime())) return value;
  return new Intl.DateTimeFormat("ru-RU", {
    day: "2-digit",
    month: "short",
    year: "numeric",
    ...(withTime ? { hour: "2-digit", minute: "2-digit" } : {}),
  }).format(date);
};

export const formatDuration = (seconds: number) => {
  const elapsed = Math.max(0, Math.floor(seconds));
  if (elapsed > 0 && elapsed < 60) return `${elapsed} с`;
  const minutes = Math.floor(elapsed / 60);
  if (minutes < 60) return `${minutes} мин`;
  const hours = formatNumber(Math.floor(minutes / 60));
  const rest = minutes % 60;
  return rest ? `${hours} ч ${rest} мин` : `${hours} ч`;
};

export const applicationStatus: Record<
  ApplicationStatus,
  { label: string; tone: "neutral" | "warning" | "success" | "danger" }
> = {
  new: { label: "Новая", tone: "neutral" },
  in_review: { label: "На рассмотрении", tone: "warning" },
  needs_info: { label: "Нужны сведения", tone: "warning" },
  interview: { label: "Обзвон", tone: "neutral" },
  accepted_pending_role: { label: "Ожидает роль", tone: "warning" },
  accepted: { label: "Принята", tone: "success" },
  rejected: { label: "Отклонена", tone: "danger" },
  check_refused: { label: "Отказ от проверки", tone: "danger" },
  withdrawn: { label: "Отозвана", tone: "danger" },
};

export const orderStatus: Record<string, string> = {
  pending: "Ожидает исполнения",
  fulfilled: "Исполнен",
  refunded: "Возвращён",
  cancelled: "Отменён",
};

export const reasonLabel = (value: string) => {
  const base = value.replace(/^staff_adjustment:/, "Корректировка: ").replace(/^staff_reset:/, "Сброс: ");
  const labels: Record<string, string> = {
    daily_activity: "Ежедневная активность",
    god_marathon: "Марафон GOD",
    shop_purchase: "Покупка в магазине",
    raffle_prize: "Приз розыгрыша",
    giveaway_prize: "Приз розыгрыша",
    shop_order_refund: "Возврат покупки",
  };
  return labels[base] || base.replaceAll("_", " ");
};

export const getErrorMessage = (value: unknown) =>
  value instanceof Error ? value.message : "Не удалось выполнить запрос.";
