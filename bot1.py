<!DOCTYPE html>
<html lang="my">
<head>
  <meta charset="UTF-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1.0, maximum-scale=1.0, user-scalable=no" />
  <title>VIP Movie — ငွေလွှဲပြေစာ ပို့ရန်</title>
  <script src="https://telegram.org/js/telegram-web-app.js"></script>
  <style>
    :root {
      --bg: #0f1117;
      --card: #181c26;
      --card-2: #202634;
      --border: #2c3446;
      --text: #f3f5fa;
      --muted: #9aa4b8;
      --primary: #3b82f6;
      --success: #16a34a;
      --danger: #ef4444;
      --danger-soft: rgba(239, 68, 68, 0.16);
      --warn-soft: rgba(245, 158, 11, 0.14);
    }
    * { box-sizing: border-box; -webkit-tap-highlight-color: transparent; }
    body {
      margin: 0;
      padding: 14px 14px 36px;
      background: var(--bg);
      color: var(--text);
      font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, "Noto Sans Myanmar", sans-serif;
      font-size: 14px;
      line-height: 1.5;
    }
    .container { max-width: 480px; margin: 0 auto; }
    .header { text-align: center; margin-bottom: 14px; }
    .header h1 { font-size: 19px; margin: 0 0 4px; font-weight: 700; }
    .header p { margin: 0; color: var(--muted); font-size: 12.5px; }

    .warn-box {
      background: var(--warn-soft);
      border: 1px solid rgba(245, 158, 11, 0.45);
      border-radius: 12px;
      padding: 11px 13px;
      margin-bottom: 14px;
      font-size: 12.8px;
      color: #fde68a;
    }
    .warn-box strong { color: #fbbf24; }

    .card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 14px;
      padding: 14px;
      margin-bottom: 14px;
    }
    .card-title {
      font-size: 13.5px;
      font-weight: 700;
      margin: 0 0 10px;
      color: #dbeafe;
    }

    .pay-item {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      margin-bottom: 8px;
    }
    .pay-item:last-child { margin-bottom: 0; }
    .pay-type { font-size: 12px; color: #93c5fd; font-weight: 700; }
    .pay-num {
      font-size: 15.5px;
      font-weight: 700;
      font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
    }
    .pay-name { font-size: 12px; color: var(--muted); }
    .copy-btn {
      background: #2563eb;
      color: #fff;
      border: none;
      border-radius: 8px;
      padding: 7px 12px;
      font-size: 12.5px;
      font-weight: 600;
      cursor: pointer;
      white-space: nowrap;
    }
    .copy-btn.copied { background: var(--success); }

    .form-group { margin-bottom: 13px; }
    .form-group:last-child { margin-bottom: 0; }
    label {
      display: block;
      font-size: 13px;
      font-weight: 600;
      margin-bottom: 6px;
      color: #e2e8f0;
    }
    .req-badge { color: #fca5a5; font-size: 11.5px; font-weight: 600; }
    .opt-badge { color: var(--muted); font-size: 11.5px; font-weight: 400; }

    select, input[type="tel"], textarea {
      width: 100%;
      background: var(--card-2);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 11px 12px;
      font-size: 14px;
      outline: none;
    }
    select:focus, input:focus, textarea:focus { border-color: var(--primary); }

    .qty-box {
      display: none;
      background: var(--card-2);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px 12px;
      margin-bottom: 13px;
    }
    .qty-box.active { display: block; }
    .qty-row { display: flex; align-items: center; justify-content: space-between; gap: 12px; }
    .stepper {
      display: inline-flex;
      align-items: center;
      background: var(--bg);
      border: 1px solid var(--border);
      border-radius: 10px;
      overflow: hidden;
    }
    .stepper button {
      width: 40px;
      height: 36px;
      background: transparent;
      color: var(--text);
      border: none;
      font-size: 18px;
      font-weight: 700;
      cursor: pointer;
    }
    .stepper span { min-width: 36px; text-align: center; font-weight: 700; font-size: 15px; }

    .total-banner {
      background: rgba(59, 130, 246, 0.14);
      border: 1px solid rgba(59, 130, 246, 0.4);
      border-radius: 10px;
      padding: 10px 12px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      margin-bottom: 13px;
    }
    .total-banner .lbl { font-size: 13px; color: #bfdbfe; }
    .total-banner .val { font-size: 16.5px; font-weight: 800; color: #60a5fa; }

    .upload-area {
      border: 1.5px dashed #475569;
      background: var(--card-2);
      border-radius: 12px;
      padding: 16px;
      text-align: center;
      cursor: pointer;
      position: relative;
    }
    .upload-area input[type="file"] {
      position: absolute;
      inset: 0;
      opacity: 0;
      cursor: pointer;
      width: 100%;
      height: 100%;
    }
    .upload-placeholder { color: var(--muted); font-size: 13px; }
    .upload-placeholder strong { color: #93c5fd; display: block; margin-bottom: 3px; }
    #previewImg {
      display: none;
      max-width: 100%;
      max-height: 240px;
      border-radius: 8px;
      margin: 10px auto 0;
      border: 1px solid var(--border);
    }

    .submit-btn {
      width: 100%;
      background: var(--success);
      color: #fff;
      border: none;
      border-radius: 12px;
      padding: 14px;
      font-size: 15px;
      font-weight: 700;
      cursor: pointer;
      margin-top: 6px;
    }
    .submit-btn:disabled { opacity: 0.55; cursor: not-allowed; }

    .alert {
      display: none;
      border-radius: 10px;
      padding: 11px 13px;
      margin-bottom: 12px;
      font-size: 13px;
    }
    .alert.error {
      display: block;
      background: var(--danger-soft);
      border: 1px solid rgba(239, 68, 68, 0.5);
      color: #fecaca;
    }

    .success-card {
      display: none;
      background: var(--card);
      border: 1px solid rgba(22, 163, 74, 0.55);
      border-radius: 14px;
      padding: 20px 16px;
      text-align: center;
    }
    .success-card.active { display: block; }
    .success-icon { font-size: 42px; margin-bottom: 8px; }
    .success-card h2 { margin: 0 0 8px; font-size: 18px; color: #86efac; }
    .success-details {
      background: var(--card-2);
      border-radius: 10px;
      padding: 12px;
      text-align: left;
      margin: 12px 0 16px;
      font-size: 13.5px;
    }
    .success-details div { margin-bottom: 5px; }
    .success-details div:last-child { margin-bottom: 0; }
    .close-btn {
      width: 100%;
      background: var(--primary);
      color: #fff;
      border: none;
      border-radius: 10px;
      padding: 12px;
      font-size: 14.5px;
      font-weight: 700;
      cursor: pointer;
    }

    .toast {
      position: fixed;
      bottom: 18px;
      left: 50%;
      transform: translateX(-50%);
      background: #1e293b;
      color: #fff;
      border: 1px solid #475569;
      padding: 8px 16px;
      border-radius: 999px;
      font-size: 12.5px;
      opacity: 0;
      pointer-events: none;
      transition: opacity 0.2s;
      z-index: 999;
    }
    .toast.show { opacity: 1; }
  </style>
</head>
<body>
  <div class="container">
    <div class="header">
      <h1>🧾 ငွေလွှဲပြေစာ ပို့ရန်</h1>
      <p>VIP Movie Multi-Bot Payment Mini App</p>
    </div>

    <div class="warn-box">
      ⚠️ <strong>အရေးကြီးသတိပေးချက်:</strong> မန်ဘာအသစ်ဝင်သူဖြစ်စေ၊ <strong>သက်တမ်းတိုး / Upgrade</strong> လုပ်သူဖြစ်စေ ငွေလွှဲပြေစာကို ဤ Mini App မှသာ ပေးပို့ပါ။ ပြေစာတစ်စောင်နှင့် Transaction ID ၆ လုံးကို တစ်ကြိမ်သာ အသုံးပြုနိုင်ပါသည်။
    </div>

    <div id="errorAlert" class="alert"></div>

    <div id="formContainer">
      <div class="card">
        <div class="card-title">💳 ငွေလွှဲရန် အကောင့်များ</div>
        <div id="paymentList"><div style="color: var(--muted);">Loading accounts...</div></div>
      </div>

      <form id="slipForm" class="card" novalidate>
        <div class="card-title">📦 ဝယ်ယူမှု အချက်အလက်</div>

        <div class="form-group">
          <label for="pkgSelect">Package ရွေးချယ်ပါ <span class="req-badge">*</span></label>
          <select id="pkgSelect" required>
            <option value="">-- Package ရွေးချယ်ပါ --</option>
          </select>
        </div>

        <div id="qtyBox" class="qty-box">
          <div class="qty-row">
            <div>
              <div style="font-weight: 600; font-size: 13px;">🎬 ဇာတ်ကား အရေအတွက်</div>
              <div style="font-size: 11.5px; color: var(--muted);">1 မှ 20 ကားအထိ ရွေးနိုင်</div>
            </div>
            <div class="stepper">
              <button type="button" id="qtyMinus">−</button>
              <span id="qtyVal">1</span>
              <button type="button" id="qtyPlus">+</button>
            </div>
          </div>
        </div>

        <div class="total-banner">
          <span class="lbl">စုစုပေါင်း ကျသင့်ငွေ</span>
          <span class="val" id="totalAmountText">0 Ks</span>
        </div>

        <div class="form-group">
          <label for="txIdInput">
            ပြေစာနံပါတ် နောက်ဆုံး ၆ လုံး (Transaction ID)
            <span class="req-badge">* (ဂဏန်း ၆ လုံး)</span>
          </label>
          <input type="tel" id="txIdInput" inputmode="numeric" maxlength="6" placeholder="ဥပမာ: 654321" autocomplete="off" required />
        </div>

        <div class="form-group">
          <label for="noteInput">
            ဝယ်လိုသော ဇာတ်ကားနာမည် / မှတ်ချက်
            <span id="noteBadge" class="opt-badge">(မထည့်လည်းရ)</span>
          </label>
          <textarea id="noteInput" rows="2" placeholder="1 Movie / အထူးကား ဝယ်ယူပါက ဇာတ်ကားနာမည် ထည့်ပေးပါ"></textarea>
        </div>

        <div class="form-group">
          <label>ငွေလွှဲပြေစာပုံ တင်ရန် <span class="req-badge">*</span></label>
          <div class="upload-area">
            <input type="file" id="slipFileInput" accept="image/*" required />
            <div class="upload-placeholder" id="uploadPlaceholder">
              <strong>📷 ပြေစာပုံ ရွေးချယ်ရန် နှိပ်ပါ</strong>
              <span>PNG / JPG (15 MB အောက်)</span>
            </div>
            <img id="previewImg" alt="Slip Preview" />
          </div>
        </div>

        <button type="submit" id="submitBtn" class="submit-btn">✅ ပြေစာ ပေးပို့မည်</button>
      </form>
    </div>

    <div id="successCard" class="success-card">
      <div class="success-icon">🎉</div>
      <h2>ပြေစာ ပေးပို့ပြီးပါပြီ!</h2>
      <p style="margin: 0; color: var(--muted); font-size: 13px;">
        Admin မှ စစ်ဆေးအတည်ပြုပြီးသည်နှင့် Bot မှတစ်ဆင့် အကြောင်းကြားပေးပါမည်။
      </p>
      <div class="success-details" id="successDetails"></div>
      <button type="button" class="close-btn" id="closeAppBtn">👍 ပိတ်မည်</button>
    </div>
  </div>

  <div id="toast" class="toast">Copied!</div>

  <script>
    (function () {
      const tg = window.Telegram && window.Telegram.WebApp ? window.Telegram.WebApp : null;
      if (tg) {
        tg.ready();
        tg.expand();
      }

      const urlParams = new URLSearchParams(window.location.search);
      const botParam = urlParams.get("bot") || "1";
      const preselectPkg = urlParams.get("pkg") || "";

      const errorAlert = document.getElementById("errorAlert");
      const paymentList = document.getElementById("paymentList");
      const pkgSelect = document.getElementById("pkgSelect");
      const qtyBox = document.getElementById("qtyBox");
      const qtyMinus = document.getElementById("qtyMinus");
      const qtyPlus = document.getElementById("qtyPlus");
      const qtyValEl = document.getElementById("qtyVal");
      const totalAmountText = document.getElementById("totalAmountText");
      const txIdInput = document.getElementById("txIdInput");
      const noteInput = document.getElementById("noteInput");
      const noteBadge = document.getElementById("noteBadge");
      const slipFileInput = document.getElementById("slipFileInput");
      const uploadPlaceholder = document.getElementById("uploadPlaceholder");
      const previewImg = document.getElementById("previewImg");
      const slipForm = document.getElementById("slipForm");
      const submitBtn = document.getElementById("submitBtn");
      const formContainer = document.getElementById("formContainer");
      const successCard = document.getElementById("successCard");
      const successDetails = document.getElementById("successDetails");
      const closeAppBtn = document.getElementById("closeAppBtn");
      const toast = document.getElementById("toast");

      let pkgMap = {};
      let currentQty = 1;

      function showToast(msg) {
        toast.textContent = msg;
        toast.classList.add("show");
        setTimeout(() => toast.classList.remove("show"), 1800);
      }

      function showError(msg) {
        if (!msg) {
          errorAlert.className = "alert";
          errorAlert.textContent = "";
          return;
        }
        errorAlert.className = "alert error";
        errorAlert.textContent = msg;
        window.scrollTo({ top: 0, behavior: "smooth" });
      }

      function formatKs(num) {
        return Number(num || 0).toLocaleString("en-US") + " Ks";
      }

      function escapeHtml(s) {
        return String(s || "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
      }

      function updatePricingUI() {
        const pkg = pkgMap[pkgSelect.value];
        if (!pkg) {
          qtyBox.classList.remove("active");
          totalAmountText.textContent = "0 Ks";
          noteBadge.className = "opt-badge";
          noteBadge.textContent = "(မထည့်လည်းရ)";
          noteInput.required = false;
          return;
        }

        if (pkg.allow_qty) {
          qtyBox.classList.add("active");
        } else {
          qtyBox.classList.remove("active");
          currentQty = 1;
          qtyValEl.textContent = "1";
        }

        if (pkg.require_note) {
          noteBadge.className = "req-badge";
          noteBadge.textContent = "* (ဇာတ်ကားနာမည် မဖြစ်မနေဖြည့်ရန်)";
          noteInput.required = true;
        } else {
          noteBadge.className = "opt-badge";
          noteBadge.textContent = "(မထည့်လည်းရ)";
          noteInput.required = false;
        }

        const total = pkg.price_int * (pkg.allow_qty ? currentQty : 1);
        totalAmountText.textContent = pkg.allow_qty
          ? `${currentQty} x ${formatKs(pkg.price_int)} = ${formatKs(total)}`
          : formatKs(total);
      }

      qtyMinus.addEventListener("click", () => {
        if (currentQty > 1) {
          currentQty--;
          qtyValEl.textContent = String(currentQty);
          updatePricingUI();
        }
      });

      qtyPlus.addEventListener("click", () => {
        if (currentQty < 20) {
          currentQty++;
          qtyValEl.textContent = String(currentQty);
          updatePricingUI();
        }
      });

      pkgSelect.addEventListener("change", () => {
        currentQty = 1;
        qtyValEl.textContent = "1";
        updatePricingUI();
      });

      txIdInput.addEventListener("input", () => {
        txIdInput.value = txIdInput.value.replace(/\D/g, "").slice(0, 6);
      });

      slipFileInput.addEventListener("change", () => {
        const f = slipFileInput.files[0];
        if (!f) {
          previewImg.style.display = "none";
          uploadPlaceholder.style.display = "block";
          return;
        }
        const reader = new FileReader();
        reader.onload = (ev) => {
          previewImg.src = ev.target.result;
          previewImg.style.display = "block";
          uploadPlaceholder.style.display = "none";
        };
        reader.readAsDataURL(f);
      });

      async function copyText(text, btn) {
        try {
          if (navigator.clipboard && navigator.clipboard.writeText) {
            await navigator.clipboard.writeText(text);
          } else {
            const ta = document.createElement("textarea");
            ta.value = text;
            document.body.appendChild(ta);
            ta.select();
            document.execCommand("copy");
            document.body.removeChild(ta);
          }
          btn.textContent = "Copied ✓";
          btn.classList.add("copied");
          showToast("Copied: " + text);
          setTimeout(() => {
            btn.textContent = "Copy";
            btn.classList.remove("copied");
          }, 1500);
        } catch (e) {
          showToast("Copy မရပါ");
        }
      }

      async function loadConfig() {
        try {
          const res = await fetch(`/api/upload-config?bot=${encodeURIComponent(botParam)}`);
          const data = await res.json();
          if (!data.ok) throw new Error("Config load failed");

          if (!data.bot_open) {
            showError("⛔ ယခု Bot ကို Admin မှ ခေတ္တပိတ်ထားပါသည်။");
            submitBtn.disabled = true;
          }

          paymentList.innerHTML = "";
          if (!data.payments || data.payments.length === 0) {
            paymentList.innerHTML = `<div style="color: var(--muted);">Admin ထံ ဆက်သွယ်မေးမြန်းပါ။</div>`;
          } else {
            data.payments.forEach((p) => {
              const row = document.createElement("div");
              row.className = "pay-item";
              row.innerHTML = `
                <div class="pay-info">
                  <div class="pay-type">${escapeHtml(p.type)}</div>
                  <div class="pay-num">${escapeHtml(p.number)}</div>
                  <div class="pay-name">${escapeHtml(p.name)}</div>
                </div>
                <button type="button" class="copy-btn">Copy</button>
              `;
              const btn = row.querySelector(".copy-btn");
              btn.addEventListener("click", () => copyText(p.number, btn));
              paymentList.appendChild(row);
            });
          }

          pkgSelect.innerHTML = `<option value="">-- Package ရွေးချယ်ပါ --</option>`;
          pkgMap = {};

          if (data.vip_packages && data.vip_packages.length > 0) {
            const ogVip = document.createElement("optgroup");
            ogVip.label = "🎬 VIP Packages";
            data.vip_packages.forEach((p) => {
              pkgMap[p.key] = p;
              const opt = document.createElement("option");
              opt.value = p.key;
              opt.textContent = `${p.name} — ${p.price}`;
              ogVip.appendChild(opt);
            });
            pkgSelect.appendChild(ogVip);
          }

          if (data.upgrade_packages && data.upgrade_packages.length > 0) {
            const ogUpg = document.createElement("optgroup");
            ogUpg.label = "🔄 Member ဟောင်း သက်တမ်းတိုး / Upgrade";
            data.upgrade_packages.forEach((u) => {
              pkgMap[u.key] = u;
              const opt = document.createElement("option");
              opt.value = u.key;
              opt.textContent = `${u.name} — ${u.price}`;
              ogUpg.appendChild(opt);
            });
            pkgSelect.appendChild(ogUpg);
          }

          if (preselectPkg && pkgMap[preselectPkg]) {
            pkgSelect.value = preselectPkg;
          }
          updatePricingUI();
        } catch (err) {
          showError("Server နှင့် ချိတ်ဆက်၍မရပါ။ ပြန်လည်ဖွင့်ကြည့်ပါ။");
        }
      }

      slipForm.addEventListener("submit", async (e) => {
        e.preventDefault();
        showError("");

        const initData = tg ? tg.initData : "";
        if (!initData) {
          showError("Telegram App အတွင်းမှသာ ဖွင့်၍ ပြေစာတင်နိုင်ပါသည်။");
          return;
        }

        const pkgKey = pkgSelect.value;
        const pkg = pkgMap[pkgKey];
        if (!pkg) {
          showError("Package တစ်ခု ရွေးချယ်ပေးပါ။");
          return;
        }

        const txId = txIdInput.value.trim();
        if (!/^\d{6}$/.test(txId)) {
          showError("Transaction ID နောက်ဆုံး ဂဏန်း ၆ လုံးကို မှန်ကန်စွာ ထည့်သွင်းပါ။");
          txIdInput.focus();
          return;
        }

        const note = noteInput.value.trim();
        if (pkg.require_note && !note) {
          showError("1 Movie / အထူးကား ဝယ်ယူရာတွင် ဝယ်လိုသော ဇာတ်ကားနာမည် (Note) ကို မဖြစ်မနေ ဖြည့်ပေးပါ။");
          noteInput.focus();
          return;
        }

        const file = slipFileInput.files[0];
        if (!file) {
          showError("ငွေလွှဲပြေစာပုံကို ရွေးချယ်ပေးပါ။");
          return;
        }
        if (file.size > 15 * 1024 * 1024) {
          showError("ပုံဖိုင်အရွယ်အစား 15 MB ထက် မကျော်ရပါ။");
          return;
        }

        const fd = new FormData();
        fd.append("initData", initData);
        fd.append("bot", botParam);
        fd.append("package", pkgKey);
        fd.append("qty", pkg.allow_qty ? String(currentQty) : "1");
        fd.append("tx_id", txId);
        fd.append("note", note);
        fd.append("slip", file);

        submitBtn.disabled = true;
        submitBtn.textContent = "⏳ ပေးပို့နေပါသည်...";

        try {
          const res = await fetch("/api/upload-slip", { method: "POST", body: fd });
          const data = await res.json();
          if (!res.ok || !data.ok) {
            throw new Error(data.error || "ပြေစာတင်ခြင်း မအောင်မြင်ပါ။");
          }

          formContainer.style.display = "none";
          successDetails.innerHTML = `
            <div>🆔 <strong>Order ID:</strong> ${escapeHtml(data.order_id)}</div>
            <div>📦 <strong>Package:</strong> ${escapeHtml(data.package_name)} (x${data.qty})</div>
            <div>💰 <strong>Amount:</strong> ${formatKs(data.amount)}</div>
            <div>🔢 <strong>TxID:</strong> ${escapeHtml(data.tx_id)}</div>
            <div>📌 <strong>Status:</strong> ⏳ စစ်နေဆဲ</div>
          `;
          successCard.classList.add("active");
        } catch (err) {
          showError(err.message || "Error ဖြစ်ပွားနေပါသည်။");
          submitBtn.disabled = false;
          submitBtn.textContent = "✅ ပြေစာ ပေးပို့မည်";
        }
      });

      closeAppBtn.addEventListener("click", () => {
        if (tg) tg.close();
      });

      loadConfig();
    })();
  </script>
</body>
</html>
