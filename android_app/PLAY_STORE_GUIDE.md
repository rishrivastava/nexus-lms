# Nexus LMS — Android APK & Google Play Store Launch Guide

## 1. Ready-to-Use Build Artifacts (Generated on This Mac)
- **Signed Release APK (for testing/sideloading on Android phones):**
  `android_app/release/NexusLMS-release.apk` (7.7 MB)
- **Signed Release AAB (Google Play Store upload format):**
  `android_app/release/NexusLMS-release.aab` (7.4 MB)
- **Debug APK:**
  `android_app/release/NexusLMS-debug.apk` (11 MB)
- **Play Store Graphics:**
  - App Icon (`512x512`): `android_app/release/playstore_icon_512.png`
  - Feature Graphic (`1024x500`): `android_app/release/playstore_feature_1024x500.png`
- **Package / Application ID:** `com.nexuslms.app`
- **Target SDK / Min SDK:** `targetSdk = 36` (Android 16) / `minSdk = 24` (Android 7.0+)

> **Important Note on Signing Key:**
> Your private upload/release keystore is stored locally at `android_app/keystore/nexus-lms-release.jks` (credentials in `android_app/keystore.properties`). Back up both files in a secure password manager — Google Play requires the same signing key for all future app updates.

---

## 2. Testing the APK Right Now on Your Phone
1. Ensure the LMS backend (`uvicorn` on port `8000`) and the Cloudflare tunnel (`./bin/cloudflared tunnel --url http://127.0.0.1:8000`) are running on this Mac.
2. Transfer `android_app/release/NexusLMS-release.apk` to your Android phone (via USB, AirDrop/Drive, or WhatsApp) and tap to install (allow *"Install unknown apps"* when prompted).
3. Open **Nexus LMS** — it connects directly to your active HTTPS Cloudflare URL.
4. Supports PDF answer sheet uploads, profile photos, state logos/banners, embedded YouTube fullscreen lectures, downloadable certificates, and persistent login sessions.

---

## 3. Before Publishing on Google Play Store (Switch to Permanent HTTPS URL)
Temporary `*.trycloudflare.com` quick tunnels reset if closed or restarted and should **not** be submitted to the Play Store.

1. **Host the FastAPI LMS permanently with HTTPS** (e.g., Render using `render.yaml`, a VPS with Nginx + Let's Encrypt SSL, or Cloud Run).
2. **Rebuild `.aab` and `.apk` with your permanent domain:**
   ```bash
   cd android_app
   ./build_for_domain.sh https://lms.yourdomain.com
   ```
   *(If uploading an update after an earlier Play Console upload, increment `versionCode` and `versionName` in `android_app/app/build.gradle.kts` first.)*

---

## 4. Step-by-Step Google Play Console Publishing Checklist

### Step 1: Create a Google Play Developer Account
- Register at https://play.google.com/console ($25 one-time fee).
- Complete **Identity Verification** (Government ID + address/organization DUNS if registering an Organization account).
  - *Tip:* **Organization accounts** can publish directly to Production after internal testing, whereas **new Personal accounts** created after Nov 2023 must run a **14-day Closed Test with at least 12 opted-in testers** before Production unlocks.

### Step 2: Create the App & Enroll in Play App Signing
1. Click **Create app** → Enter **Nexus LMS**, select **App**, **Free**, accept declarations.
2. Under **Test and release → Setup → App integrity → Play App Signing**, accept Google Play App Signing (recommended; your local `.jks` acts as the Upload Key when uploading `.aab`).

### Step 3: Complete Store Listing & Required Compliance Forms
1. **Main Store Listing:**
   - Upload `playstore_icon_512.png` (512×512).
   - Upload `playstore_feature_1024x500.png` (1024×500).
   - Add 2–8 phone screenshots (`1080×1920` or `9:16`) of Student Signup, Dashboard, Course Player, and State Schemes.
2. **App Content (Policy → App content):**
   - **Privacy Policy URL:** Host a public `/privacy-policy` page on your LMS domain disclosing student account info (name, email, phone, state, optional UDISE) and answer-sheet uploads.
   - **Data Safety Form:** Declare collection of Name, Email, Phone, Education/State metadata, and User-Uploaded Files (PDFs/images) encrypted in transit via HTTPS; disclose how users can request account deletion.
   - **Account Deletion URL / Policy:** Because students can create accounts in-app (`/signup`), Google Play requires a public web link or instructions showing how users can request account & data deletion.
   - **App Access (Login Credentials for Reviewers):** Provide a dedicated review test account + password in Play Console → *App access* so Google reviewers can test signing in without waiting for manual admin approval!
   - **Target Audience & Content Rating:** Complete the IARC questionnaire (typically *Everyone / Education*, target age 13+ or 18+ depending on audience; avoid marking under-13 unless complying with Google Play Families policy).

### Step 4: Upload `.aab` & Submit for Review
1. Start with **Testing → Internal testing** (to verify Play Store delivery on your own phone), or **Closed testing** (14-day requirement if Personal account).
2. Upload **`android_app/release/NexusLMS-release.aab`** (never `.apk` — Play Store requires `.aab`).
3. Add release notes, save, and submit to **Google Review** (typically 2–7 days for new apps).
4. Once approved, promote the release to **Production** to go live worldwide on the Play Store.
