#pragma once

#include <HalStorage.h>

#include <cstdint>

#include "activities/Activity.h"
#include "util/ReviewTsv.h"

// Flashcard review fed by Lingua on the Mac. The Mac decides what is due; this
// screen shows /review/due.tsv in order, appends each press to
// /review/grades.tsv and remembers its place in /review/state.bin.
//
// Dated decks (design/2026-12-01-review-dated-deck.md): with a trusted clock,
// cards whose `due` is still ahead wait for their day, today's cards come in
// rounds of ROUND_SIZE, and "again" cards repeat at the end of the round and
// once more on the next day (/review/again.bin). Without a clock, or with an
// undated deck, the whole deck is "today".
//
// Two decks: Spanish (Repaso) in /review and Burmese (Mingala) in /review/my, each
// with its own due.tsv, state.bin and again.bin; grades from both go to
// /review/grades.tsv (the Mac routes them by card id). With both present, Review
// opens on a pick screen.
class ReviewActivity final : public Activity {
 public:
  static constexpr char DUE_PATH[] = "/review/due.tsv";
  static constexpr char BURMESE_DUE_PATH[] = "/review/my/due.tsv";
  static bool hasDeck() { return Storage.exists(DUE_PATH) || Storage.exists(BURMESE_DUE_PATH); }
  static constexpr uint32_t ROUND_SIZE = 12;  // today's cards are worked through in rounds of this many
  static constexpr uint32_t MAX_CARRY = 64;   // "again" cards remembered for the next day

  ReviewActivity(GfxRenderer& renderer, MappedInputManager& mappedInput) : Activity("Review", renderer, mappedInput) {}

  void onEnter() override;
  void onExit() override;
  void loop() override;
  void render(RenderLock&&) override;

 private:
  enum class State { Pick, Front, Back, RoundDone, DoneToday, Done, NoDeck, SdError };

  void useDeck(const char* dir);
  void openDeck();
  void loadNext();
  bool grade(bool good);
  void afterRound();
  bool startRepeats(const uint32_t* list, uint32_t count);
  void showRepeat();
  void endRepeats();
  void rememberForTomorrow(uint32_t offset);
  void fail(const char* detail);

  static int readDueByte(void* ctx);

  State state = State::NoDeck;
  HalFile dueFile;
  uint32_t dueSize = 0;
  ReviewTsv::LineReader reader{&ReviewActivity::readDueByte, this, 0};
  ReviewTsv::Card card;

  int64_t now = 0;           // trusted clock at entry; 0 = no clock, every card is due
  uint32_t dayKey = 0;       // latest `due` already reached: identifies "today" without time zones
  uint32_t savedOffset = 0;  // offset of the next unseen card, as in state.bin
  uint32_t roundBase = 0;    // cards done before today started, as in state.bin
  uint32_t doneLines = 0;    // cards before savedOffset
  uint32_t todayTotal = 0;   // today's cards, done and left
  uint32_t tomorrow = 0;     // cards that come due within a day of `now`
  uint32_t reviewed = 0;

  // "again" offsets: this round's (repeated at round end) and yesterday's (repeated first).
  uint32_t roundAgain[ROUND_SIZE] = {};
  uint32_t roundAgainCount = 0;
  uint32_t carry[MAX_CARRY] = {};
  uint32_t carryCount = 0;
  const uint32_t* repeatList = nullptr;
  uint32_t repeatCount = 0;
  uint32_t repeatIndex = 0;

  char duePath[24] = "";  // the open deck's files (useDeck)
  char statePath[24] = "";
  char againPath[24] = "";
  char errorDetail[48] = "";
};
