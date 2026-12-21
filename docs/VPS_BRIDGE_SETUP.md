# Option 1 + Option 2 Setup (Full Flexibility on Any Wi-Fi)

You have **both** modes integrated:

## Mode 1 — Option A (Zero Setup, Any Wi-Fi / 4G / 5G)
Works immediately with no static IP and no API keys:
1. Open the **Trading** tab on your laptop or phone (via Tailscale Serve).
2. Use **Watchlist**, **Charts**, **Backtest**, **Daily Reports**, and **Alerts**.
3. Tap **Copy Ticket (Option A)** on any Report Card and place the order in your **Angel One mobile app / Chrome** (no static IP rule applies to the app).
4. Tap **Log Placed Manually** to record the trade in `live_trades` journal.

## Mode 2 — Option B via Mumbai Cloud VPS Bridge (Any Wi-Fi on Phone/Laptop, Fixed IPv4 on VPS)
Use this when you want **real Angel One SmartAPI orders** while switching Wi-Fi/hotspots freely:

1. **Create a small Mumbai VPS** (e.g., AWS Lightsail `ap-south-1` or DigitalOcean `blr1`) with a **fixed public IPv4**.
2. **Whitelist that VPS IPv4** in `smartapi.angelone.in` app settings.
3. **Install Tailscale** on both the VPS and your laptop/phone (so the bridge is **never** exposed to the public internet).
4. **On the VPS**, copy the repo (or `server/trading/broker/`), install requirements, and set `.env`:
   ```env
   ANGEL_API_KEY=...
   ANGEL_CLIENT_CODE=...
   ANGEL_PIN=...
   ANGEL_TOTP_SECRET=...
   VPS_BRIDGE_TOKEN=<generate-a-long-random-secret>
   ```
5. **Run the bridge bound ONLY to the VPS Tailscale IP:**
   ```bash
   uvicorn server.trading.broker.vps_bridge:bridge_app --host <VPS_TAILSCALE_IP> --port 8100
   ```
6. **On your laptop `.env`**, point Jessi at the bridge (no Angel One secrets even needed on the laptop for orders!):
   ```env
   ANGEL_VPS_BRIDGE_URL=http://<VPS_TAILSCALE_IP>:8100
   VPS_BRIDGE_TOKEN=<same-random-secret>
   ANGEL_WHITELISTED_IP=<VPS_PUBLIC_IPV4>
   ```
7. Restart Jessi — **`Manual Live`** approvals and **`KILL SWITCH`** (`cancel-all`) automatically route through the Mumbai VPS's fixed IPv4, no matter which Wi-Fi or mobile hotspot your laptop/phone uses!
