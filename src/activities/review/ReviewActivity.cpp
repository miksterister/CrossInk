#include "ReviewActivity.h"

#include <GfxRenderer.h>
#include <I18n.h>
#include <Logging.h>

#include <algorithm>
#include <cstdio>
#include <cstring>
#include <ctime>
#include <iterator>

#include "MappedInputManager.h"
#include "components/UITheme.h"
#include "fontIds.h"

namespace {
constexpr char GRADES_PATH[] = "/review/grades.tsv";
constexpr char STATE_PATH[] = "/review/state.bin";
constexpr int FRONT_MAX_LINES = 4;
constexpr int HINT_MAX_LINES = 2;
constexpr int BACK_MAX_LINES = 8;

uint32_t readSavedOffset() {
  HalFile f;
  if (!Storage.openFileForRead("REVIEW", STATE_PATH, f)) return 0;
  uint8_t b[4] = {};
  const bool ok = f.read(b, sizeof(b)) == static_cast<int>(sizeof(b));
  f.close();
  return ok ? (b[0] | b[1] << 8 | b[2] << 16 | static_cast<uint32_t>(b[3]) << 24) : 0;
}

bool writeSavedOffset(uint32_t offset) {
  HalFile f;
  if (!Storage.openFileForWrite("REVIEW", STATE_PATH, f)) return false;
  const uint8_t b[4] = {static_cast<uint8_t>(offset), static_cast<uint8_t>(offset >> 8),
                        static_cast<uint8_t>(offset >> 16), static_cast<uint8_t>(offset >> 24)};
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

// ponytail: one pass over the unread tail to show "N left"; 512 bytes of stack,
// no heap. A 10,000-card deck is ~0.5 MB of reads. Drop the count if that is slow.
uint32_t countLinesFrom(HalFile& file, uint32_t offset, uint32_t size) {
  if (offset >= size || !file.seek(offset)) return 0;
  uint8_t buf[512];
  uint32_t lines = 0;
  int last = '\n';
  int n;
  while ((n = file.read(buf, sizeof(buf))) > 0) {
    lines += static_cast<uint32_t>(std::count(buf, buf + n, '\n'));
    last = buf[n - 1];
  }
  return lines + (last != '\n' ? 1 : 0);
}

uint32_t unixTimeOrZero() {
  const time_t now = time(nullptr);
  return now >= 946684800 && static_cast<uint64_t>(now) <= UINT32_MAX ? static_cast<uint32_t>(now) : 0;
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
}  // namespace

int ReviewActivity::readDueByte(void* ctx) { return static_cast<ReviewActivity*>(ctx)->dueFile.read(); }

void ReviewActivity::onEnter() {
  Activity::onEnter();
  reviewed = 0;
  openDeck();
  requestUpdate();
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
  if (!Storage.exists(DUE_PATH)) {
    snprintf(errorDetail, sizeof(errorDetail), "%s", DUE_PATH);
    state = State::NoDeck;
    return;
  }
  if (!Storage.openFileForRead("REVIEW", DUE_PATH, dueFile)) return fail("cannot open due.tsv");
  dueSize = dueFile.fileSize();

  uint32_t offset = readSavedOffset();
  if (offset > dueSize) offset = 0;  // a different deck: start over
  totalLines = countLinesFrom(dueFile, 0, dueSize);
  linesLeft = countLinesFrom(dueFile, offset, dueSize);
  if (!dueFile.seek(offset)) return fail("seek failed in due.tsv");
  reader = ReviewTsv::LineReader(&ReviewActivity::readDueByte, this, offset);
  LOG_INF("REVIEW", "deck %lu bytes, resume at %lu, %lu lines left", static_cast<unsigned long>(dueSize),
          static_cast<unsigned long>(offset), static_cast<unsigned long>(linesLeft));
  loadNext();
}

void ReviewActivity::loadNext() {
  const uint32_t skippedBefore = reader.skipped();
  const auto result = reader.next(card);
  const uint32_t skippedNow = reader.skipped() - skippedBefore;
  linesLeft -= std::min(linesLeft, skippedNow);
  if (skippedNow) LOG_INF("REVIEW", "skipped %lu malformed line(s)", static_cast<unsigned long>(skippedNow));

  if (result == ReviewTsv::LineReader::Result::Card) {
    state = State::Front;
  } else if (reader.position() < dueSize) {
    fail("read failed in due.tsv");
  } else {
    state = State::Done;
  }
}

bool ReviewActivity::grade(bool good) {
  char line[ReviewTsv::kMaxGradeLineBytes];
  const size_t len = ReviewTsv::formatGradeLine(line, sizeof(line), unixTimeOrZero(), card.id, good);
  // Grade first, then move the offset: a reset in between re-shows one card
  // (a duplicate grade) instead of losing one.
  if (len == 0 || !appendGradeLine(line, len)) {
    fail("cannot write grades.tsv");
    return false;
  }
  if (!writeSavedOffset(reader.lineEnd())) {
    fail("cannot write state.bin");
    return false;
  }
  ++reviewed;
  if (linesLeft) --linesLeft;
  loadNext();
  // a full round behind us and cards still ahead: pause on the round screen
  if (state == State::Front && (totalLines - linesLeft) % ROUND_SIZE == 0) state = State::RoundDone;
  return true;
}

void ReviewActivity::loop() {
  using Button = MappedInputManager::Button;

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

  // Done or error: any button exits.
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
  const uint32_t done = totalLines - std::min(linesLeft, totalLines);
  const auto rounds = static_cast<unsigned long>((totalLines + ROUND_SIZE - 1) / ROUND_SIZE);

  renderer.clearScreen();

  if (state == State::Front || state == State::Back) {
    const int frontHeight =
        renderer.getLineHeight(UI_12_FONT_ID) *
        static_cast<int>(
            renderer.wrappedText(UI_12_FONT_ID, card.front, textWidth, FRONT_MAX_LINES, EpdFontFamily::BOLD).size());
    int y = state == State::Front ? std::max(metrics.topPadding, (bottom - frontHeight) / 2)
                                  : metrics.topPadding + metrics.headerHeight / 2;
    y = drawWrapped(renderer, UI_12_FONT_ID, y, card.front, textWidth, FRONT_MAX_LINES, EpdFontFamily::BOLD);
    if (*card.hint) {
      y = drawWrapped(renderer, SMALL_FONT_ID, y + metrics.verticalSpacing, card.hint, textWidth, HINT_MAX_LINES);
    }
    if (state == State::Back) {
      y += metrics.verticalSpacing;
      renderer.drawLine(metrics.contentSidePadding, y, pageWidth - metrics.contentSidePadding, y);
      drawWrapped(renderer, UI_10_FONT_ID, y + metrics.verticalSpacing * 2, card.back, textWidth, BACK_MAX_LINES);
    }

    const uint32_t leftInRound = std::min(ROUND_SIZE - done % ROUND_SIZE, std::max<uint32_t>(linesLeft, 1));
    snprintf(buf, sizeof(buf), tr(STR_REVIEW_ROUND_LEFT_FORMAT), static_cast<unsigned long>(done / ROUND_SIZE + 1),
             rounds, static_cast<unsigned long>(leftInRound));
    renderer.drawCenteredText(SMALL_FONT_ID, bottom - renderer.getLineHeight(SMALL_FONT_ID), buf);

    const auto labels = state == State::Front ? mappedInput.mapLabels(mappedInput.withBackArrow(tr(STR_BACK)),
                                                                      tr(STR_REVIEW_FLIP), "", "")
                                              : mappedInput.mapLabels(mappedInput.withBackArrow(tr(STR_BACK)), "",
                                                                      tr(STR_REVIEW_AGAIN), tr(STR_REVIEW_GOOD));
    GUI.drawButtonHints(renderer, labels.btn1, labels.btn2, labels.btn3, labels.btn4);
  } else {
    const int mid = bottom / 2;
    if (state == State::RoundDone) {
      snprintf(buf, sizeof(buf), tr(STR_REVIEW_ROUND_DONE_FORMAT), static_cast<unsigned long>(done / ROUND_SIZE),
               rounds);
      renderer.drawCenteredText(UI_12_FONT_ID, mid - 20, buf, true, EpdFontFamily::BOLD);
      snprintf(buf, sizeof(buf), tr(STR_REVIEW_ROUND_NEXT_FORMAT), static_cast<unsigned long>(linesLeft));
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
