#include "ReviewActivity.h"

#include <Bitmap.h>
#include <GfxRenderer.h>
#include <I18n.h>
#include <Logging.h>
#include <TrustedTime.h>

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <iterator>

#include "MappedInputManager.h"
#include "components/UITheme.h"
#include "fontIds.h"

namespace {
constexpr char GRADES_PATH[] = "/review/grades.tsv";
constexpr char SPANISH_DIR[] = "/review";
constexpr char BURMESE_DIR[] = "/review/my";
constexpr int FRONT_MAX_LINES = 4;
constexpr int HINT_MAX_LINES = 2;
constexpr int BACK_MAX_LINES = 8;
constexpr int64_t DAY_SECS = 86400;

uint32_t le32(const uint8_t* b) { return b[0] | b[1] << 8 | b[2] << 16 | static_cast<uint32_t>(b[3]) << 24; }

void putLe32(uint8_t* b, uint32_t v) {
  b[0] = static_cast<uint8_t>(v);
  b[1] = static_cast<uint8_t>(v >> 8);
  b[2] = static_cast<uint8_t>(v >> 16);
  b[3] = static_cast<uint8_t>(v >> 24);
}

// state.bin: offset [, dayKey, roundBase] as u32 LE. The 4-byte form is the
// pre-dated-deck file; its missing fields read as 0.
bool readSavedState(const char* path, uint32_t& offset, uint32_t& key, uint32_t& base) {
  offset = key = base = 0;
  HalFile f;
  if (!Storage.openFileForRead("REVIEW", path, f)) return false;
  uint8_t b[12] = {};
  const int n = f.read(b, sizeof(b));
  f.close();
  if (n < 4) return false;
  offset = le32(b);
  if (n >= 12) {
    key = le32(b + 4);
    base = le32(b + 8);
  }
  return true;
}

bool writeSavedState(const char* path, uint32_t offset, uint32_t key, uint32_t base) {
  HalFile f;
  if (!Storage.openFileForWrite("REVIEW", path, f)) return false;
  uint8_t b[12];
  putLe32(b, offset);
  putLe32(b + 4, key);
  putLe32(b + 8, base);
  const bool ok = f.write(b, sizeof(b)) == sizeof(b) && f.sync();
  return f.close() && ok;
}

// Appends one complete line. If a reset cut the previous append short, end
// that fragment first so this grade stays a line of its own; the Mac skips
// the malformed fragment.
bool appendGradeLine(const char* line, size_t len) {
  bool needNewline = false;
  HalFile probe;
  if (Storage.openFileForRead("REVIEW", GRADES_PATH, probe)) {
    const size_t size = probe.fileSize();
    needNewline = size > 0 && probe.seek(size - 1) && probe.read() != '\n';
    probe.close();
  }
  HalFile f = Storage.open(GRADES_PATH, O_WRONLY | O_CREAT | O_AT_END);
  if (!f) return false;
  const bool ok = (!needNewline || f.write("\n", 1) == 1) && f.write(line, len) == len && f.sync();
  return f.close() && ok;
}

struct DeckScan {
  uint32_t before = 0;    // lines that start before the saved offset (done)
  uint32_t dueLeft = 0;   // lines from the offset on that are due by `now`
  uint32_t tomorrow = 0;  // lines from the offset on that come due within a day
  uint32_t dayKey = 0;    // largest dated `due` that is <= now
};

// One streaming pass over due.tsv with 512 bytes of stack and no heap: field 5
// of each line is `due` (lines are escaped, so a literal tab only separates
// fields). ponytail: a full pass per entry; a 10,000-card deck is ~0.5 MB.
DeckScan scanDeck(HalFile& file, uint32_t offset, int64_t now) {
  DeckScan out;
  if (!file.seek(0)) return out;
  uint8_t buf[512];
  uint32_t pos = 0, lineStart = 0;
  int field = 0;
  uint64_t due = 0;
  bool digits = true, any = false;
  auto endLine = [&]() {
    const uint32_t d = field >= 4 && digits && due > 0 && due <= UINT32_MAX ? static_cast<uint32_t>(due) : 0;
    if (lineStart < offset) {
      ++out.before;
    } else if (now == 0 || d == 0 || d <= now) {
      ++out.dueLeft;
    } else if (d <= now + DAY_SECS) {
      ++out.tomorrow;
    }
    if (now != 0 && d != 0 && d <= now && d > out.dayKey) out.dayKey = d;
    field = 0;
    due = 0;
    digits = true;
    any = false;
  };
  int n;
  while ((n = file.read(buf, sizeof(buf))) > 0) {
    for (int i = 0; i < n; ++i, ++pos) {
      const uint8_t c = buf[i];
      if (c == '\n') {
        endLine();
        lineStart = pos + 1;
        continue;
      }
      any = true;
      if (c == '\t') {
        ++field;
      } else if (field == 4) {
        digits = digits && c >= '0' && c <= '9';
        if (digits && due <= UINT32_MAX) due = due * 10 + (c - '0');
      }
    }
  }
  if (any) endLine();  // a final line without '\n'
  return out;
}

uint32_t stampNow() {
  const int64_t t = trustedtime::trustedNow();
  return t > 0 && t <= UINT32_MAX ? static_cast<uint32_t>(t) : 0;
}

// Draws up to maxLines of wrapped text centred at y; returns the y below it.
int drawWrapped(const GfxRenderer& renderer, int fontId, int y, const char* text, int maxWidth, int maxLines,
                EpdFontFamily::Style style = EpdFontFamily::REGULAR) {
  const int lineHeight = renderer.getLineHeight(fontId);
  for (const auto& line : renderer.wrappedText(fontId, text, maxWidth, maxLines, style)) {
    renderer.drawCenteredText(fontId, y, line.c_str(), true, style);
    y += lineHeight;
  }
  return y;
}

// A field "img:<name>" is a picture of the text, drawn by the Mac sync for scripts these fonts
// can't show (Burmese): /review/img/<name>, a BMP. Draws it centred at y when `draw`; returns
// its height (0 if the file is missing or unreadable, so the card just shows nothing there).
constexpr char IMG_PREFIX[] = "img:";
bool isPicture(const char* field) { return strncmp(field, IMG_PREFIX, sizeof(IMG_PREFIX) - 1) == 0; }

int drawPicture(const GfxRenderer& renderer, int y, const char* field, int maxWidth, bool draw) {
  char path[64];
  snprintf(path, sizeof(path), "/review/img/%s", field + sizeof(IMG_PREFIX) - 1);
  HalFile file;
  if (!Storage.openFileForRead("REVIEW", path, file)) return 0;
  Bitmap bitmap(file);
  int height = 0;
  if (bitmap.parseHeaders() == BmpReaderError::Ok) {
    const int width = std::min(bitmap.getWidth(), maxWidth);
    height = bitmap.getHeight() * width / std::max(bitmap.getWidth(), 1);  // drawBitmap scales a wide one down
    if (draw) renderer.drawBitmap(bitmap, (renderer.getScreenWidth() - width) / 2, y, maxWidth, 0);
  } else {
    LOG_ERR("REVIEW", "Bad picture %s", path);
  }
  file.close();
  return height;
}

// A card field: a picture, or up to maxLines of wrapped text. Returns the y below it.
int drawField(const GfxRenderer& renderer, int fontId, int y, const char* text, int maxWidth, int maxLines,
              EpdFontFamily::Style style = EpdFontFamily::REGULAR) {
  if (isPicture(text)) return y + drawPicture(renderer, y, text, maxWidth, true);
  return drawWrapped(renderer, fontId, y, text, maxWidth, maxLines, style);
}
}  // namespace

int ReviewActivity::readDueByte(void* ctx) { return static_cast<ReviewActivity*>(ctx)->dueFile.read(); }

void ReviewActivity::onEnter() {
  Activity::onEnter();
  reviewed = 0;
  const bool spanish = Storage.exists(DUE_PATH);
  if (spanish && Storage.exists(BURMESE_DUE_PATH)) {
    state = State::Pick;
  } else {
    useDeck(spanish ? SPANISH_DIR : BURMESE_DIR);
    openDeck();
  }
  requestUpdate();
}

void ReviewActivity::useDeck(const char* dir) {
  snprintf(duePath, sizeof(duePath), "%s/due.tsv", dir);
  snprintf(statePath, sizeof(statePath), "%s/state.bin", dir);
  snprintf(againPath, sizeof(againPath), "%s/again.bin", dir);
}

void ReviewActivity::onExit() {
  dueFile.close();
  Activity::onExit();
}

void ReviewActivity::fail(const char* detail) {
  LOG_ERR("REVIEW", "%s", detail);
  snprintf(errorDetail, sizeof(errorDetail), "%s", detail);
  state = State::SdError;
}

void ReviewActivity::openDeck() {
  roundAgainCount = carryCount = 0;
  repeatList = nullptr;
  if (!Storage.exists(duePath)) {
    snprintf(errorDetail, sizeof(errorDetail), "%s", duePath);
    state = State::NoDeck;
    return;
  }
  if (!Storage.openFileForRead("REVIEW", duePath, dueFile)) return fail("cannot open due.tsv");
  dueSize = dueFile.fileSize();
  now = trustedtime::trustedNow();

  uint32_t storedKey = 0;
  readSavedState(statePath, savedOffset, storedKey, roundBase);
  if (savedOffset > dueSize) savedOffset = storedKey = roundBase = 0;  // a different deck: start over
  const DeckScan scan = scanDeck(dueFile, savedOffset, now);
  doneLines = scan.before;
  dayKey = scan.dayKey;
  if (storedKey != dayKey || roundBase > doneLines) {
    roundBase = doneLines;  // a new day: its rounds start here
    if (!writeSavedState(statePath, savedOffset, dayKey, roundBase)) LOG_ERR("REVIEW", "cannot write state.bin");
  }
  todayTotal = (doneLines - roundBase) + scan.dueLeft;
  tomorrow = scan.tomorrow;

  // Yesterday's "again" cards come first, once.
  HalFile f;
  if (now != 0 && Storage.openFileForRead("REVIEW", againPath, f)) {
    uint8_t b[4];
    const bool hasKey = f.read(b, sizeof(b)) == static_cast<int>(sizeof(b));
    const bool earlierDay = !hasKey || le32(b) != dayKey;  // today's file keeps collecting
    while (hasKey && earlierDay && carryCount < MAX_CARRY && f.read(b, sizeof(b)) == static_cast<int>(sizeof(b))) {
      const uint32_t off = le32(b);
      if (off < savedOffset) carry[carryCount++] = off;  // only cards already passed
    }
    f.close();
    if (earlierDay) Storage.remove(againPath);
  }

  LOG_INF("REVIEW", "deck %lu bytes, resume at %lu, today %lu (done %lu), tomorrow %lu, carry %lu, clock %s",
          static_cast<unsigned long>(dueSize), static_cast<unsigned long>(savedOffset),
          static_cast<unsigned long>(todayTotal), static_cast<unsigned long>(doneLines - roundBase),
          static_cast<unsigned long>(tomorrow), static_cast<unsigned long>(carryCount), now ? "yes" : "no");

  if (carryCount && startRepeats(carry, carryCount)) return;
  if (!dueFile.seek(savedOffset)) return fail("seek failed in due.tsv");
  reader = ReviewTsv::LineReader(&ReviewActivity::readDueByte, this, savedOffset);
  loadNext();
}

void ReviewActivity::loadNext() {
  const uint32_t skippedBefore = reader.skipped();
  const auto result = reader.next(card);
  const uint32_t skippedNow = reader.skipped() - skippedBefore;
  if (skippedNow) LOG_INF("REVIEW", "skipped %lu malformed line(s)", static_cast<unsigned long>(skippedNow));

  if (result == ReviewTsv::LineReader::Result::Card) {
    // The deck is sorted by `due`: the first card that is not due yet ends today.
    state = now == 0 || card.due == 0 || card.due <= now ? State::Front : State::DoneToday;
  } else if (reader.position() < dueSize) {
    fail("read failed in due.tsv");
  } else {
    state = State::Done;
  }
}

bool ReviewActivity::grade(bool good) {
  char line[ReviewTsv::kMaxGradeLineBytes];
  const size_t len = ReviewTsv::formatGradeLine(line, sizeof(line), stampNow(), card.id, good);
  // Grade first, then move the offset: a reset in between re-shows one card
  // (a duplicate grade) instead of losing one.
  if (len == 0 || !appendGradeLine(line, len)) {
    fail("cannot write grades.tsv");
    return false;
  }
  ++reviewed;

  if (repeatList) {  // a repeat is practice: no offset, no further repeats
    ++repeatIndex;
    showRepeat();
    return true;
  }

  const uint32_t start = reader.lineStart();
  if (!writeSavedState(statePath, reader.lineEnd(), dayKey, roundBase)) {
    fail("cannot write state.bin");
    return false;
  }
  savedOffset = reader.lineEnd();
  ++doneLines;
  if (!good) {
    if (roundAgainCount < ROUND_SIZE) roundAgain[roundAgainCount++] = start;
    rememberForTomorrow(start);
  }
  loadNext();
  afterRound();
  return true;
}

// After a normal grade: at the end of a round (or of today's cards), repeat
// this round's "again" cards, then pause on the round screen.
void ReviewActivity::afterRound() {
  const bool fullRound = (doneLines - roundBase) % ROUND_SIZE == 0;
  if ((fullRound || state != State::Front) && roundAgainCount && startRepeats(roundAgain, roundAgainCount)) return;
  if (state == State::Front && fullRound) state = State::RoundDone;
}

bool ReviewActivity::startRepeats(const uint32_t* list, uint32_t count) {
  repeatList = list;
  repeatCount = count;
  repeatIndex = 0;
  showRepeat();
  return state != State::SdError;
}

void ReviewActivity::showRepeat() {
  while (repeatIndex < repeatCount) {
    const uint32_t off = repeatList[repeatIndex];
    if (off < dueSize && dueFile.seek(off)) {
      reader = ReviewTsv::LineReader(&ReviewActivity::readDueByte, this, off);
      if (reader.next(card) == ReviewTsv::LineReader::Result::Card) {
        state = State::Front;
        return;
      }
    }
    ++repeatIndex;  // unreadable: skip it
  }
  endRepeats();
}

void ReviewActivity::endRepeats() {
  const bool wasRound = repeatList == roundAgain;
  repeatList = nullptr;
  repeatCount = repeatIndex = 0;
  (wasRound ? roundAgainCount : carryCount) = 0;
  if (!dueFile.seek(savedOffset)) return fail("seek failed in due.tsv");
  reader = ReviewTsv::LineReader(&ReviewActivity::readDueByte, this, savedOffset);
  loadNext();
  if (wasRound && state == State::Front && doneLines > roundBase && (doneLines - roundBase) % ROUND_SIZE == 0) {
    state = State::RoundDone;
  }
}

// again.bin: u32 dayKey, then u32 offsets of cards graded "again" that day.
void ReviewActivity::rememberForTomorrow(uint32_t offset) {
  if (now == 0) return;  // no clock, no "tomorrow"
  bool fresh = true;
  HalFile probe;
  if (Storage.openFileForRead("REVIEW", againPath, probe)) {
    uint8_t b[4];
    const size_t size = probe.fileSize();
    fresh = probe.read(b, sizeof(b)) != static_cast<int>(sizeof(b)) || le32(b) != dayKey;
    probe.close();
    if (!fresh && size >= 4 + 4 * MAX_CARRY) return;  // full
    if (fresh) Storage.remove(againPath);
  }
  HalFile f = Storage.open(againPath, O_WRONLY | O_CREAT | O_AT_END);
  if (!f) {
    LOG_ERR("REVIEW", "cannot write again.bin");
    return;
  }
  uint8_t b[8];
  putLe32(b, dayKey);
  putLe32(b + 4, offset);
  const bool ok = fresh ? f.write(b, 8) == 8 : f.write(b + 4, 4) == 4;
  if (!(ok && f.sync())) LOG_ERR("REVIEW", "cannot write again.bin");
  f.close();
}

void ReviewActivity::loop() {
  using Button = MappedInputManager::Button;

  if (state == State::Pick) {
    if (mappedInput.wasPressed(Button::Back)) {
      finishAfterBackPress();
      return;
    }
    const bool spanish = mappedInput.wasReleased(Button::Left) || mappedInput.wasReleased(Button::PageBack);
    const bool burmese = mappedInput.wasReleased(Button::Right) || mappedInput.wasReleased(Button::PageForward);
    if (spanish || burmese) {
      {
        RenderLock lock(*this);
        useDeck(spanish ? SPANISH_DIR : BURMESE_DIR);
        openDeck();
      }
      requestUpdate();
    }
    return;
  }

  if (state == State::Front || state == State::Back) {
    if (mappedInput.wasPressed(Button::Back)) {
      finishAfterBackPress();  // leaves without grading; the card shows again next time
      return;
    }
    if (state == State::Front) {
      if (mappedInput.wasReleased(Button::Confirm)) {
        {
          RenderLock lock(*this);
          state = State::Back;
        }
        requestUpdate();
      }
      return;
    }
    const bool again = mappedInput.wasReleased(Button::Left) || mappedInput.wasReleased(Button::PageBack);
    const bool good = mappedInput.wasReleased(Button::Right) || mappedInput.wasReleased(Button::PageForward);
    if (again || good) {
      {
        RenderLock lock(*this);  // the card text lives in the reader's line buffer
        grade(good);
      }
      requestUpdate();
    }
    return;
  }

  if (state == State::RoundDone) {
    if (mappedInput.wasPressed(Button::Back)) {
      finishAfterBackPress();  // the next round starts here next time
      return;
    }
    if (mappedInput.wasReleased(Button::Confirm) || mappedInput.wasReleased(Button::Right) ||
        mappedInput.wasReleased(Button::PageForward)) {
      {
        RenderLock lock(*this);
        state = State::Front;
      }
      requestUpdate();
    }
    return;
  }

  // Done, done for today or error: any button exits.
  if (mappedInput.wasPressed(Button::Back)) {
    finishAfterBackPress();
    return;
  }
  constexpr Button kExitButtons[] = {Button::Confirm, Button::Left,  Button::Right,    Button::Up,
                                     Button::Down,    Button::Power, Button::PageBack, Button::PageForward};
  if (std::any_of(std::begin(kExitButtons), std::end(kExitButtons),
                  [this](Button b) { return mappedInput.wasReleased(b); })) {
    finish();
  }
}

void ReviewActivity::render(RenderLock&&) {
  const auto& metrics = UITheme::getInstance().getMetrics();
  const int pageWidth = renderer.getScreenWidth();
  const int pageHeight = renderer.getScreenHeight();
  const int textWidth = pageWidth - metrics.contentSidePadding * 2;
  const int bottom = pageHeight - metrics.buttonHintsHeight - metrics.verticalSpacing;
  char buf[64];
  const uint32_t done = doneLines - roundBase;  // today's cards graded
  const uint32_t left = todayTotal > done ? todayTotal - done : 0;
  const auto rounds = static_cast<unsigned long>(std::max<uint32_t>((todayTotal + ROUND_SIZE - 1) / ROUND_SIZE, 1));

  renderer.clearScreen();

  if (state == State::Front || state == State::Back) {
    const int frontHeight =
        isPicture(card.front)
            ? drawPicture(renderer, 0, card.front, textWidth, false)
            : renderer.getLineHeight(UI_12_FONT_ID) *
                  static_cast<int>(
                      renderer.wrappedText(UI_12_FONT_ID, card.front, textWidth, FRONT_MAX_LINES, EpdFontFamily::BOLD)
                          .size());
    int y = state == State::Front ? std::max(metrics.topPadding, (bottom - frontHeight) / 2)
                                  : metrics.topPadding + metrics.headerHeight / 2;
    y = drawField(renderer, UI_12_FONT_ID, y, card.front, textWidth, FRONT_MAX_LINES, EpdFontFamily::BOLD);
    if (*card.hint) {
      y = drawField(renderer, SMALL_FONT_ID, y + metrics.verticalSpacing, card.hint, textWidth, HINT_MAX_LINES);
    }
    if (state == State::Back) {
      y += metrics.verticalSpacing;
      renderer.drawLine(metrics.contentSidePadding, y, pageWidth - metrics.contentSidePadding, y);
      drawField(renderer, UI_10_FONT_ID, y + metrics.verticalSpacing * 2, card.back, textWidth, BACK_MAX_LINES);
    }

    if (repeatList) {
      snprintf(buf, sizeof(buf), tr(STR_REVIEW_REPEAT_FORMAT), static_cast<unsigned long>(repeatCount - repeatIndex));
    } else {
      const uint32_t leftInRound = std::min(ROUND_SIZE - done % ROUND_SIZE, std::max<uint32_t>(left, 1));
      snprintf(buf, sizeof(buf), tr(STR_REVIEW_ROUND_LEFT_FORMAT), static_cast<unsigned long>(done / ROUND_SIZE + 1),
               rounds, static_cast<unsigned long>(leftInRound));
    }
    renderer.drawCenteredText(SMALL_FONT_ID, bottom - renderer.getLineHeight(SMALL_FONT_ID), buf);

    const auto labels = state == State::Front ? mappedInput.mapLabels(mappedInput.withBackArrow(tr(STR_BACK)),
                                                                      tr(STR_REVIEW_FLIP), "", "")
                                              : mappedInput.mapLabels(mappedInput.withBackArrow(tr(STR_BACK)), "",
                                                                      tr(STR_REVIEW_AGAIN), tr(STR_REVIEW_GOOD));
    GUI.drawButtonHints(renderer, labels.btn1, labels.btn2, labels.btn3, labels.btn4);
  } else {
    const int mid = bottom / 2;
    if (state == State::Pick) {
      renderer.drawCenteredText(UI_12_FONT_ID, mid, tr(STR_REVIEW_PICK), true, EpdFontFamily::BOLD);
      const auto labels = mappedInput.mapLabels(mappedInput.withBackArrow(tr(STR_BACK)), "", tr(STR_REVIEW_SPANISH),
                                                tr(STR_REVIEW_BURMESE));
      GUI.drawButtonHints(renderer, labels.btn1, labels.btn2, labels.btn3, labels.btn4);
      renderer.displayBuffer();
      return;
    }
    if (state == State::RoundDone) {
      snprintf(buf, sizeof(buf), tr(STR_REVIEW_ROUND_DONE_FORMAT), static_cast<unsigned long>(done / ROUND_SIZE),
               rounds);
      renderer.drawCenteredText(UI_12_FONT_ID, mid - 20, buf, true, EpdFontFamily::BOLD);
      snprintf(buf, sizeof(buf), tr(STR_REVIEW_ROUND_NEXT_FORMAT), static_cast<unsigned long>(left));
      renderer.drawCenteredText(UI_10_FONT_ID, mid + 15, buf);
      const auto labels =
          mappedInput.mapLabels(mappedInput.withBackArrow(tr(STR_BACK)), tr(STR_REVIEW_NEXT_ROUND), "", "");
      GUI.drawButtonHints(renderer, labels.btn1, labels.btn2, labels.btn3, labels.btn4);
      renderer.displayBuffer();
      return;
    }
    if (state == State::Done) {
      snprintf(buf, sizeof(buf), tr(STR_REVIEW_DONE_FORMAT), static_cast<unsigned long>(reviewed));
      renderer.drawCenteredText(UI_12_FONT_ID, mid, buf, true, EpdFontFamily::BOLD);
    } else if (state == State::DoneToday) {
      renderer.drawCenteredText(UI_12_FONT_ID, mid - 20, tr(STR_REVIEW_DONE_TODAY), true, EpdFontFamily::BOLD);
      if (tomorrow) {
        snprintf(buf, sizeof(buf), tr(STR_REVIEW_TOMORROW_FORMAT), static_cast<unsigned long>(tomorrow));
        renderer.drawCenteredText(UI_10_FONT_ID, mid + 15, buf);
      }
    } else {
      renderer.drawCenteredText(UI_12_FONT_ID, mid - 20,
                                state == State::NoDeck ? tr(STR_REVIEW_NO_DECK) : tr(STR_REVIEW_SD_ERROR), true,
                                EpdFontFamily::BOLD);
      renderer.drawCenteredText(UI_10_FONT_ID, mid + 15, errorDetail);
    }
    const auto labels = mappedInput.mapLabels(mappedInput.withBackArrow(tr(STR_BACK)), "", "", "");
    GUI.drawButtonHints(renderer, labels.btn1, labels.btn2, labels.btn3, labels.btn4);
  }

  renderer.displayBuffer();
}
