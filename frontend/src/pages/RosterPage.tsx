import { useSearchParams } from "react-router-dom";
import { useAuth } from "../auth";
import { Notice, PageTitle } from "../components/ui";
import { MajesticMembers } from "./MajesticMembers";

export function RosterPage({ scope = "member" }: { scope?: "member" | "staff" }) {
  const { me } = useAuth();
  const [query] = useSearchParams();
  const staff = scope === "staff";
  const permissions = me?.permissions;
  const canLinkPrimary = Boolean(permissions?.roles_verified && permissions.roster_link_primary);
  const canLinkSecondary = Boolean(permissions?.roles_verified && permissions.roster_link_secondary);
  const staffRead = Boolean(staff && (permissions?.leadership || permissions?.superadmin));
  const limitedRoster = staff && !staffRead && !permissions?.member;
  const allowed = staff ? staffRead || canLinkPrimary : permissions?.member;

  if (!allowed) {
    return <Notice tone="error">{staff ? "Состав семьи доступен рекрутерам и руководству GOD Dynasty."
      : "Состав семьи доступен участникам GOD Dynasty."}</Notice>;
  }

  const endpoint = staffRead ? "/api/admin/majestic-family/members"
    : limitedRoster ? "/api/staff/majestic-roster-links/members" : "/api/me/majestic-family/members";
  const recruitment = staff && canLinkPrimary;
  const staticId = recruitment ? query.get("static") ?? "" : "";
  const discordFilter = recruitment ? query.get("discord") ?? "" : "";
  return (
    <section className="member-roster">
      <PageTitle title="Состав семьи" />
      <div className="majestic-family">
        <MajesticMembers key={`${me?.user.id}:${endpoint}:${staticId}:${discordFilter}`} endpoint={endpoint}
          canLinkDiscord={canLinkPrimary} canLinkSecondary={canLinkSecondary} showRecentEvents={!limitedRoster}
          recruitment={recruitment} initialStatic={staticId} initialDiscord={discordFilter}
          canRecover={permissions?.majestic_recovery} />
      </div>
    </section>
  );
}
