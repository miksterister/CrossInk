#pragma once

#include <HalStorage.h>

#include <cstdint>

#include "activities/Activity.h"
#include "util/ReviewTsv.h"

// Flashcard review fed by Lingua on the Mac. The Mac decides what is due; this
// screen shows /review/due.tsv in order, appends each press to
// /review/grades.tsv and remembers its place in /review/state.bin.
class ReviewActivity final : public Activity {
 public:
  static constexpr char DUE_PATH[] = "/review/due.tsv";
  static constexpr uint32_t ROUND_SIZE = 12;  // a deck is worked through in rounds of this many cards

  ReviewActivity(GfxRenderer& renderer, MappedInputManager& mappedInput) : Activity("Review", renderer, mappedInput) {}

  void onEnter() override;
  void onExit() override;
  void loop() override;
  void render(RenderLock&&) override;

 private:
  enum class State { Front, Back, RoundDone, Done, NoDeck, SdError };

  void openDeck();
  void loadNext();
  bool grade(bool good);
  void fail(const char* detail);

  static int readDueByte(void* ctx);

  State state = State::NoDeck;
  HalFile dueFile;
  uint32_t dueSize = 0;
  ReviewTsv::LineReader reader{&ReviewActivity::readDueByte, this, 0};
  ReviewTsv::Card card;
  uint32_t linesLeft = 0;   // lines from the current card to the end of due.tsv
  uint32_t totalLines = 0;  // lines in due.tsv; done = total - left, so rounds survive sleep
  uint32_t reviewed = 0;
  char errorDetail[48] = "";
};
