import { AuthProvider } from "../../auth";
import { MajesticAuctionsPage } from "../MajesticAuctionsPage";

export default function MarketplaceAuction() {
  return <AuthProvider><MajesticAuctionsPage /></AuthProvider>;
}
