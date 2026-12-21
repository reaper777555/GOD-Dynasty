import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import { apiRequest } from "../api/client";
import { Button, ErrorState, LoadingState } from "../components/ui";
import { useResource } from "../hooks";
import { getErrorMessage } from "../lib";
import { LeaveMarker, type LeaveMarkerData } from "./LeaveMarker";
import "./member-next-gathering.css";

const memberGatherings = "/api/me/gatherings";
const startTime = new Intl.DateTimeFormat("ru-RU", {
  dateStyle: "long", timeStyle: "short", timeZone: "Europe/Moscow",
});
const responses = [
  { value: "going", label: "Буду" },
  { value: "late", label: "Опоздаю" },
  { value: "declined", label: "Не смогу" },
] as const;
type Response = typeof responses[number]["value"];
type Phase = "current" | "upcoming";
const phaseLabels: Record<Phase, string> = { current: "Идёт сейчас", upcoming: "Следующий сбор" };

interface Gathering {
  auto_capture?: boolean;
  leave?: LeaveMarkerData;
  id: string;
  title: string;
  starts_at: string;
  location: string | null;
  voice_url: string | null;
  voice_name: string | null;
  announcement_url: string;
  response: Response | null;
  publication_revision: number;
  can_respond: boolean;
  needs_binding: boolean;
  awaiting_result?: boolean;
}

export function MemberNextGathering() {
  const { data, loading, error, reload } = useResource<Record<Phase, Gathering | null>>(
    memberGatherings, undefined, { pollIntervalMs: 15_000 },
  );
  const hasGatherings = data && (data.current || data.upcoming);
  return <section className="panel member-next-gathering" aria-labelledby="member-next-gathering-title">
    <h2 id="member-next-gathering-title">Сборы</h2>
    {loading && !data ? <LoadingState /> : null}
    {error ? <ErrorState message={error} onRetry={() => void reload()} /> : null}
    {data && !hasGatherings && !error ? <p className="text-muted">Сборов пока нет.</p> : null}
    {data && hasGatherings && !error ? <div className="member-next-gathering__cards">
      {(["current", "upcoming"] as const).map(phase => {
        const gathering = data[phase];
        return gathering ? <GatheringDetails
          key={`${gathering.id}:${gathering.publication_revision}`} gathering={gathering} phase={phase} refresh={reload}
        /> : null;
      })}
    </div> : null}
  </section>;
}

function GatheringDetails({ gathering, phase, refresh }: {
  gathering: Gathering; phase: Phase; refresh: () => Promise<void>;
}) {
  const [saving, setSaving] = useState(false);
  const [feedback, setFeedback] = useState<{ text: string; error: boolean } | null>(null);
  const pending = useRef(false);

  async function answer(response: Response) {
    if (gathering.auto_capture || pending.current || gathering.response === response) return;
    pending.current = true;
    setSaving(true);
    setFeedback(null);
    try {
      await apiRequest(`${memberGatherings}/${gathering.id}/rsvp`, {
        method: "PUT", body: JSON.stringify({ response, publication_revision: gathering.publication_revision }),
        signal: AbortSignal.timeout(12_000),
      });
      setFeedback({ text: "Ответ сохранён.", error: false });
    } catch (error) {
      setFeedback({ text: getErrorMessage(error), error: true });
    } finally {
      await refresh();
      pending.current = false;
      setSaving(false);
    }
  }

  const titleId = `member-gathering-${gathering.id}`;
  return <article className="member-next-gathering__card" aria-labelledby={titleId}>
    <p className="member-next-gathering__phase">{gathering.awaiting_result ? "Ожидаем итог Majestic" : phaseLabels[phase]}</p>
    <div className="member-next-gathering__summary">
      <div>
        <h3 id={titleId}>{gathering.title}</h3>
        <LeaveMarker value={gathering.leave} context="event" />
        <time dateTime={gathering.starts_at}>{startTime.format(new Date(gathering.starts_at))} МСК</time>
        <p>{gathering.location || "Место сбора уточняется"}</p>
      </div>
      {gathering.auto_capture ? <p className="text-muted">Участие зачтётся по итогу Majestic.</p>
        : <div className="member-next-gathering__links">
        {gathering.voice_url ? <a className="button button--primary" href={gathering.voice_url} target="_blank" rel="noopener noreferrer">
          {gathering.voice_name ? `Войти в голосовой канал «${gathering.voice_name}»` : "Войти в голосовой канал"}
        </a> : null}
        <a className="text-link" href={gathering.announcement_url} target="_blank" rel="noopener noreferrer">Объявление в Discord</a>
      </div>}
    </div>
    {gathering.auto_capture ? null : gathering.can_respond ? <div className="member-next-gathering__responses" role="group" aria-label="Ваш ответ на сбор" aria-busy={saving}>
      {responses.map(({ value, label }) => <Button key={value} type="button"
        variant={gathering.response === value ? "primary" : "secondary"} disabled={saving}
        aria-pressed={gathering.response === value} onClick={() => void answer(value)}>{label}</Button>)}
    </div> : gathering.needs_binding ? <p>Для ответа <Link className="text-link" to="/dashboard/support?category=static_id">привяжите Static ID</Link>.</p> : null}
    {feedback ? <p role={feedback.error ? "alert" : "status"}>{feedback.text}</p> : null}
  </article>;
}
