import * as React from "react";
import "./leave-marker.css";

export type LeaveMarkerData = {
  kind: "afk" | "leave"; starts_at: number; ends_at: number | null; exempt?: boolean;
} | { kind?: never; exempt: true };

export function LeaveMarker({value, context = "roster"}: {
  value?: LeaveMarkerData; context?: "event" | "row" | "roster" | "profile";
}) {
  if (!value) return null;
  if (!value.kind) return <span className="god-absence" data-kind="private">Освобождён</span>;
  const {kind, ends_at, exempt} = value;
  const event = context === "event" || context === "row";
  const label = kind === "leave" ? "В отпуске" : "АФК";
  const when = (t: number, withTime: boolean) => new Date(t * 1000).toLocaleString("ru-RU", {
    timeZone: "Europe/Moscow", day: "2-digit", month: "2-digit",
    ...(withTime ? {hour: "2-digit", minute: "2-digit"} : {}),
  });
  const midnight = ends_at !== null && kind === "leave" && (ends_at + 10800) % 86400 === 0;
  const term = !ends_at ? "без срока" : midnight ? "по " + when(ends_at - 1, false) : "до " + when(ends_at, true);
  const optional = exempt ? "Участие по желанию" : "Без освобождения от сбора";
  const tip = event ? (exempt ? "Можно прийти добровольно. Пропуск не учитывается." :
    "АФК оформлено после объявления сбора или одновременно с ним.") :
    (ends_at ? "Возврат " + when(ends_at, true) + " МСК" : "Без даты возврата") +
    (kind === "leave" ? ". Играть можно. Вход не завершает отпуск." : "");
  if (context === "row") return <span className="god-absence" data-kind={kind} title={tip}
    aria-label={label + " " + term + ". " + optional}>
    {kind === "leave" ? "Отпуск" : "АФК"} {term}
  </span>;
  const chip = <span className="god-absence" data-kind={kind} title={tip}>
    <svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor"
      strokeWidth="1.8" strokeLinecap="round" strokeLinejoin="round" width="15" height="15">
      <path d={kind === "leave" ? "M3 9V6q0-2 2-2h14q2 0 2 2v13q0 2-2 2H5q-2 0-2-2V9h18M8 2v4m8-4v4M8 15l3 3 5-6" :
        "M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M12 7v5l3 2"}/>
    </svg>
    <span>{label} · {term}{event && <small>{optional}</small>}</span>
  </span>;
  return context === "profile" ? <a href="/dashboard/leave?tab=mine" className="god-absence-link">{chip}</a> : chip;
}

export function LeaveFineWarning() {
  const anchor = React.useRef<HTMLDivElement>(null);
  const [target, setTarget] = React.useState("");
  const [result, setResult] = React.useState<{id:string; leave?:LeaveMarkerData; failed?:boolean}>();
  React.useEffect(() => {
    const form = anchor.current?.closest("form");
    if (!form) return;
    const read = () => {
      const id = (form.elements.namedItem("user_id") as HTMLInputElement)?.value.trim();
      const action = (form.elements.namedItem("adjustment_type") as HTMLSelectElement)?.value;
      setTarget(["deduct", "fine"].includes(action) ? id || "-" : "");
    };
    read();
    form.addEventListener("input", read);
    form.addEventListener("change", read);
    return () => { form.removeEventListener("input", read); form.removeEventListener("change", read); };
  }, []);
  const valid = /^[1-9]\d{0,18}$/.test(target);
  React.useEffect(() => {
    if (!valid) { setResult(undefined); return; }
    const abort = new AbortController();
    const check = async () => {
      try {
        const r = await fetch("/api/staff/adjustments/leave/" + target, {
          cache:"no-store", credentials:"same-origin", signal:abort.signal, headers:{Accept:"application/json"},
        });
        const json = r.ok && await r.json();
        if (!json?.ok || !("leave" in json)) throw new Error();
        if (!abort.signal.aborted) setResult({id:target, leave:json.leave});
      } catch {
        if (!abort.signal.aborted) setResult({id:target, failed:true});
      }
    };
    const timer = setTimeout(check, 240);
    const refresh = setInterval(() => { if (!document.hidden) void check(); }, 30000);
    return () => {clearInterval(refresh); clearTimeout(timer); abort.abort();};
  }, [target, valid]);
  const data = valid && result?.id === target ? result : null;
  return <div ref={anchor} role="status" className="god-leave-warning" hidden={!target}>
    {target && <>
      {data?.leave && <LeaveMarker value={data.leave} />}
      <strong>{data?.leave?.kind === "leave" ? "Участник сейчас в отпуске. " : ""}
        За пропуск сбора с освобождением штрафовать нельзя.</strong>
      <span>{data?.failed ? "Статус недоступен. Сверь даты в календаре отпусков." :
        valid && !data ? "Проверяем отпуск и АФК…" :
        "Проверь отметку на момент сбора. По другой причине списание доступно."}</span>
    </>}
  </div>;
}
