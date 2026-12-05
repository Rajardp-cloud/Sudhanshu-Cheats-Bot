# Telegram Static QR Payment & Auto-Verification Bot

Yeh bot users ko aapke **products/options** (`Mod APK`, `Course`, etc.) dikhata hai, har option ke liye aapka **same Static QR (`assets/payment_qr.jpg`)** bhejta hai, aur **Option C (Bank SMS / UPI Notification Forwarder + UTR Match + Admin Fallback)** se payment verify karke auto-delivery karta hai.

---

## 1. Windows par Bot kaise chalayein

1. Folder me `start_bot.bat` par **double-click** karein, **ya** PowerShell me chalayein:
   ```powershell
   cd C:\Users\xdrao\.gemini\antigravity\scratch\telegram-qr-payment-bot
   .\.venv\Scripts\python.exe main.py
   ```
2. Bot start hone par 2 cheezein ek saath chalengi:
   - **Telegram Bot** (long-polling — bina kisi extra setup ke Windows par chalega)
   - **Bank Webhook Server** (`http://localhost:8080/webhook/payment`)

> **Security Tip:** `.env` me aapka `BOT_TOKEN` aur `WEBHOOK_SECRET` hai. Is file ko kabhi kisi ke saath share na karein. Agar token chat me share hua ho, to suraksha ke liye `@BotFather` par `/revoke` karke naya token `.env` me update karna best practice hai. Also `.env` me `WEBHOOK_SECRET` ko apni pasand ke strong password se badal lein.

---

## 2. Products / Options & Delivery kaise edit karein (`products.json`)

`products.json` open karein aur apne items, prices, aur delivery content update karein:

- `delivery_type: "text"` → `delivery_content` me text ya link likhein.
- `delivery_type: "link"` → `delivery_content` me channel invite ya download URL likhein.
- `delivery_type: "file"` → apni file `deliverables/` folder me rakhein aur `delivery_content` me `"deliverables/your_file.zip"` likhein.

---

## 3. Android Phone ko Windows Bot se kaise jodein (Option C)

Aapka Windows PC ghar ke Wi-Fi par hai, isliye Android phone ke SMS/Notification webhook ko Windows `localhost:8080` tak bhejne ke liye ek free HTTPS tunnel (jaise **Cloudflare Tunnel** ya **ngrok**) chalayein:

### Step A: Tunnel URL banayein (Windows PowerShell)
```powershell
winget install Cloudflare.cloudflared
cloudflared tunnel --url http://localhost:8080
```
Isse aapko ek URL milega, jaise: `https://something-random.trycloudflare.com`

### Step B: Android Phone me **MacroDroid** setup karein
1. Play Store se **MacroDroid** install karein aur **Notification Access** / **SMS permission** allow karein.
2. Naya **Macro** banayein:
   - **Trigger:**
     - *Notification → Notification Received* (Select your Bank / Navi / GPay / PhonePe / Paytm Business apps)
     - **OR** *SMS Received* (Filter text containing `credited` or `received`)
   - **Action:** *Web Interactions → HTTP Request*
     - **Method:** `POST`
     - **URL:** `https://YOUR-TUNNEL-URL.trycloudflare.com/webhook/payment`
     - **Content Type:** `application/json`
     - **Headers:** `X-Webhook-Secret` = (same value as `WEBHOOK_SECRET` in `.env`)
     - **Request Body:**
       ```json
       {
         "source": "macrodroid",
         "text": "{notification}"
       }
       ```
       *(SMS trigger ke liye `{sms_message}` use karein)*

---

## 4. Testing & Admin Commands

- Telegram bot me `/admin` bhejein (sirf `ADMIN_IDS` ke liye kaam karega).
- Bina phone connect kiye turant test karne ke liye Telegram me admin se bhejein:
  ```text
  /addtx 299 412345678901
  ```
  Phir kisi user account se `Mod APK (₹299)` select karke `✅ I Have Paid (Submit UTR)` me `412345678901` daalein — bot turant auto-verify karke deliver kar dega!
- Same UTR dobara use karne par bot block kar dega.
- Agar phone offline ho ya SMS me UTR na aaye, to har pending order Admin ko **Approve ✅ / Reject ❌** buttons ke saath milta hai.
