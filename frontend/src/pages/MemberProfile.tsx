import { useEffect } from "react";
import { Link } from "react-router-dom";
import { useAuth } from "../auth";
import { Avatar, Notice } from "../components/ui";
import { useResource } from "../hooks";
import { LeaveMarker, type LeaveMarkerData } from "./LeaveMarker";

interface Identity {
  leave?: LeaveMarkerData;
  static_id: string;
  display_name: string;
  nickname: string;
  verified: boolean;
  sync_status?: "pending" | "synced" | "blocked";
}

interface IdentityResponse { ok: boolean; identity: Identity | null }
const staticIdRequest = "/dashboard/support?category=static_id";

function IdentityStatus({ identity }: { identity: Identity }) {
  return <div className="member-identity">
    <div className="member-identity__id">
      <span>Static ID</span> <strong>#{identity.static_id}</strong>
      {!identity.verified ? <small>На проверке</small> : null}
    </div>
    <div className="member-identity__actions">
      <Link to={staticIdRequest} className="text-link">Исправить Static ID</Link>
    </div>
    {identity.sync_status ? <p className="member-identity__message" role="status">
      {identity.sync_status === "synced" ? <>В Discord <strong><bdi>{identity.nickname}</bdi></strong></>
        : identity.sync_status === "pending" ? "Ожидаем подтверждение Discord."
          : <>Discord не применил имя. <Link to="/dashboard/support" className="text-link">Открыть поддержку</Link></>}
    </p> : null}
  </div>;
}

export function MemberProfile() {
  const { me } = useAuth();
  const resource = useResource<IdentityResponse>(me ? "/api/me/identity" : null, undefined, { pollIntervalMs: 45_000 });
  const identity = resource.data?.identity;
  const reload = resource.reload;
  useEffect(() => {
    if (identity?.sync_status !== "pending") return;
    const interval = window.setInterval(() => {
      if (!document.hidden) void reload();
    }, 4_000);
    return () => window.clearInterval(interval);
  }, [identity?.sync_status, reload]);
  if (!me) return null;
  return <section className="member-profile" aria-labelledby="member-profile-name">
    <div className="member-profile__name">
      <Avatar name={me.user.display_name} src={me.user.avatar_url ?? undefined} size="md" />
      <div>
        <p>Личный кабинет</p>
        <h1 id="member-profile-name">{identity?.display_name || me.user.display_name}</h1>
        <LeaveMarker value={identity?.leave} context="profile" />
      </div>
    </div>
    {identity ? <IdentityStatus identity={identity} /> : null}
    {me.permissions.member && resource.data?.identity === null && !resource.error ? <div className="member-identity member-identity--unlinked">
      <p className="member-identity__id">Static ID ещё не подтверждён</p>
      <Link className="button button--outline" to={staticIdRequest}>Привязать Static ID</Link>
    </div> : null}
    {resource.error && !identity ? <Notice tone="warning"><span>{resource.error}</span> <button type="button" className="text-link" onClick={() => void resource.reload()}>Повторить</button></Notice> : null}
  </section>;
}
