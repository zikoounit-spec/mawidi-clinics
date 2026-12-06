/**
 * موعدي السريع — Google Apps Script Backend (0 MAD)
 * الصق هذا الكود في: Google Sheets > Extensions > Apps Script
 * ثم انشره عبر: Deploy > New deployment > Web app (Execute as: Me, Who has access: Anyone)
 */

const SHEET_NAME = "Appointments";
const GOOGLE_MAPS_REVIEW_URL = "https://g.page/r/YOUR_CLINIC_REVIEW_LINK/review";

function getOrCreateSheet_() {
  const ss = SpreadsheetApp.getActiveSpreadsheet();
  let sheet = ss.getSheetByName(SHEET_NAME);
  if (!sheet) {
    sheet = ss.insertSheet(SHEET_NAME);
    sheet.appendRow([
      "Timestamp",
      "Date",
      "Time",
      "Patient Name",
      "Patient Phone",
      "Treatment",
      "Status",
      "Review Link"
    ]);
    sheet.getRange(1, 1, 1, 8).setFontWeight("bold");
  }
  return sheet;
}

function doGet(e) {
  const action = (e && e.parameter && e.parameter.action) || "booked";
  const date = (e && e.parameter && e.parameter.date) || "";
  const sheet = getOrCreateSheet_();
  const data = sheet.getDataRange().getValues();
  const booked = [];

  if (action === "booked" && date) {
    for (let i = 1; i < data.length; i++) {
      const rowDate = String(data[i][1]).trim();
      const rowTime = String(data[i][2]).trim();
      const rowStatus = String(data[i][6]).trim().toLowerCase();
      if (rowDate === date && rowStatus !== "cancelled" && rowStatus !== "ملغى") {
        booked.push(rowTime);
      }
    }
  }

  return ContentService
    .createTextOutput(JSON.stringify({ ok: true, date: date, booked: booked }))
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

    if (!date || !time || !name) {
      return ContentService
        .createTextOutput(JSON.stringify({ ok: false, error: "missing_fields" }))
        .setMimeType(ContentService.MimeType.JSON);
    }

    const sheet = getOrCreateSheet_();
    const data = sheet.getDataRange().getValues();
    for (let i = 1; i < data.length; i++) {
      const rowDate = String(data[i][1]).trim();
      const rowTime = String(data[i][2]).trim();
      const rowStatus = String(data[i][6]).trim().toLowerCase();
      if (rowDate === date && rowTime === time && rowStatus !== "cancelled" && rowStatus !== "ملغى") {
        return ContentService
          .createTextOutput(JSON.stringify({ ok: false, error: "slot_taken" }))
          .setMimeType(ContentService.MimeType.JSON);
      }
    }

    sheet.appendRow([
      new Date(),
      date,
      time,
      name,
      phone,
      treatment,
      "New",
      GOOGLE_MAPS_REVIEW_URL
    ]);

    return ContentService
      .createTextOutput(JSON.stringify({ ok: true }))
      .setMimeType(ContentService.MimeType.JSON);
  } finally {
    lock.releaseLock();
  }
}
