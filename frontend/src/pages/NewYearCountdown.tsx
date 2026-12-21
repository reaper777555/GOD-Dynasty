import { useEffect, useState } from "react";

const midnight = Date.parse("2027-01-01T00:00:00+03:00");

function CalendarLeaf({ label, value }: { label: string; value: number }) {
  const [frames, setFrames] = useState({ value, previous: value });
  if (value !== frames.value) setFrames({ value, previous: frames.value });
  const current = String(value).padStart(2, "0");
  const previous = String(frames.previous).padStart(2, "0");
  return <div className="calendar-leaf">
    <dt>{label}</dt>
    <dd aria-label={current}>
      <span className="calendar-leaf__value">{current}</span>
      {previous !== current ? <span key={`${previous}-${current}`} className="calendar-leaf__turn" aria-hidden="true">
        <span className="calendar-leaf__old">{previous}</span><span className="calendar-leaf__new">{current}</span>
      </span> : null}
    </dd>
  </div>;
}

export function NewYearCountdown() {
  const [now, setNow] = useState(Date.now);
  useEffect(() => {
    let timer: number;
    const tick = () => {
      window.clearTimeout(timer);
      const current = Date.now();
      setNow(current);
      if (!document.hidden && current < midnight) {
        timer = window.setTimeout(tick, 1_000 - current % 1_000);
      }
    };
    tick();
    document.addEventListener("visibilitychange", tick);
    return () => {
      window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", tick);
    };
  }, []);

  if (now >= midnight) return <p className="winter-countdown__greeting">С Новым 2027 годом!</p>;
  const seconds = Math.ceil((midnight - now) / 1_000);
  const parts = [
    ["Дни", Math.floor(seconds / 86_400)],
    ["Часы", Math.floor(seconds / 3_600) % 24],
    ["Минуты", Math.floor(seconds / 60) % 60],
    ["Секунды", seconds % 60],
  ] as const;
  return <div className="winter-countdown">
    <p id="countdown-label">До Нового года <span>по МСК</span></p>
    <dl role="timer" aria-labelledby="countdown-label" aria-live="off">
      {parts.map(([label, value]) => <CalendarLeaf key={label} label={label} value={value} />)}
    </dl>
  </div>;
}
