/**
 * موعدي السريع — لوحة التحكم الحية (Google Sheets + Apps Script)
 * الصق هذا الكود في: Google Sheets > Extensions > Apps Script
 * ثم انشره عبر: Deploy > New deployment > Web app (Execute as: Me, Who has access: Anyone)
 */

const APPOINTMENTS_SHEET = "Appointments";
const SERVICES_SHEET = "Services";
const GOOGLE_MAPS_REVIEW_URL = "https://g.page/r/YOUR_CLINIC_REVIEW_LINK/review";

function getOrCreateSheets_() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();

  let appSheet = ss.getSheetByName(APPOINTMENTS_SHEET);
  if (!appSheet) {
    appSheet = ss.insertSheet(APPOINTMENTS_SHEET);
    appSheet.appendRow([
      "Timestamp", "Date", "Time", "Patient Name",
      "Patient Phone", "Treatment", "Price", "Status", "Review Link"
    ]);
    appSheet.getRange(1, 1, 1, 9).setFontWeight("bold");
  }

  let srvSheet = ss.getSheetByName(SERVICES_SHEET);
  if (!srvSheet) {
    srvSheet = ss.insertSheet(SERVICES_SHEET);
    srvSheet.appendRow(["ID", "Name (AR)", "Name (FR/EN)", "Price", "Active"]);
    srvSheet.getRange(1, 1, 1, 5).setFontWeight("bold");
    srvSheet.appendRow(["1", "استشارة وفحص شامل", "Consultation", "200 درهم", true]);
    srvSheet.appendRow(["2", "تبييض الأسنان بالليزر", "Blanchiment Laser", "1500 درهم", true]);
    srvSheet.appendRow(["3", "زراعة وتقويم الأسنان", "Implant / Orthodontie", "حسب الحالة", true]);
    srvSheet.appendRow(["4", "جلسة تجميل / ليزر", "Soin Esthétique / Laser", "800 درهم", true]);
  }

  return { appSheet, srvSheet };
}

function getActiveServices_(srvSheet) {
  const rows = srvSheet.getDataRange().getValues();
  const services = [];
  for (let i = 1; i < rows.length; i++) {
    const id = String(rows[i][0] || "").trim();
    const name = String(rows[i][1] || "").trim();
    const nameAlt = String(rows[i][2] || "").trim();
    const price = String(rows[i][3] || "").trim();
    const active = rows[i][4] === true || String(rows[i][4]).toUpperCase() === "TRUE";
    if (name && active) {
      services.push({ id: id || String(i), name: name, name_alt: nameAlt || name, price: price });
    }
  }
  return services;
}

function getBookedSlots_(appSheet, date) {
  const data = appSheet.getDataRange().getValues();
  const booked = [];
  if (!date) return booked;
  for (let i = 1; i < data.length; i++) {
    const rowDate = String(data[i][1]).trim();
    const rowTime = String(data[i][2]).trim();
    const rowStatus = String(data[i][7]).trim().toLowerCase();
    if (rowDate === date && rowStatus !== "cancelled" && rowStatus !== "ملغى") {
      booked.push(rowTime);
    }
  }
  return booked;
}

function doGet(e) {
  const action = (e && e.parameter && e.parameter.action) || "init";
  const date = (e && e.parameter && e.parameter.date) || "";
  const { appSheet, srvSheet } = getOrCreateSheets_();

  const payload = { ok: true, date: date };
  if (action === "init" || action === "services") {
    payload.services = getActiveServices_(srvSheet);
  }
  if (action === "init" || action === "booked") {
    payload.booked = getBookedSlots_(appSheet, date);
  }

  return ContentService
    .createTextOutput(JSON.stringify(payload))
    .setMimeType(ContentService.MimeType.JSON);
}

function doPost(e) {
  const lock = LockService.getScriptLock();
  lock.waitLock(10000);
  try {
    const payload = JSON.parse(e.postData.contents || "{}");
    const date = String(payload.date || "").trim();
    const time = String(payload.time || "").trim();
    const name = String(payload.name || "").trim();
    const phone = String(payload.phone || "").trim();
    const treatment = String(payload.treatment || "").trim();
    const price = String(payload.price || "").trim();

    if (!date || !time || !name) {
      return ContentService
        .createTextOutput(JSON.stringify({ ok: false, error: "missing_fields" }))
        .setMimeType(ContentService.MimeType.JSON);
    }

    const { appSheet } = getOrCreateSheets_();
    const booked = getBookedSlots_(appSheet, date);
    if (booked.indexOf(time) !== -1) {
      return ContentService
        .createTextOutput(JSON.stringify({ ok: false, error: "slot_taken" }))
        .setMimeType(ContentService.MimeType.JSON);
    }

    appSheet.appendRow([
      new Date(), date, time, name, phone,
      treatment, price, "New", GOOGLE_MAPS_REVIEW_URL
    ]);

    return ContentService
      .createTextOutput(JSON.stringify({ ok: true }))
      .setMimeType(ContentService.MimeType.JSON);
  } finally {
    lock.releaseLock();
  }
}
