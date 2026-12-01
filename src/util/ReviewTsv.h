#pragma once

#include <cstddef>
#include <cstdint>

// Line parsing and offset bookkeeping for the flashcard review files on the SD card:
//   /review/due.tsv     card_id \t front \t back [\t hint [\t due]]   (written by the Mac)
//   /review/grades.tsv  unix_time \t card_id \t again|good    (appended by the X4)
// UTF-8, one record per line, '\n' line ends, no header. Inside fields a tab is
// written "\t", a newline "\n" and a backslash "\\"; other bytes are literal.
//
// Pure C++: no Arduino or HAL includes, so host tests compile it directly.
namespace ReviewTsv {

constexpr size_t kMaxLineBytes = 1024;  // line content, excluding the '\n'
constexpr size_t kMaxFieldBytes = 512;  // after unescaping; longer fields are cut at a UTF-8 boundary
constexpr size_t kMaxIdBytes = 64;
constexpr size_t kMaxGradeLineBytes = 96;

struct Card {
  const char* id = "";
  const char* front = "";
  const char* back = "";
  const char* hint = "";  // "" when the field is empty or missing
  uint32_t due = 0;       // unix time the card becomes due (local midnight, set by the Mac); 0 = due now
};

// card_id: 1-64 bytes of [A-Za-z0-9_-].
bool isValidCardId(const char* s, size_t len);

// Largest length <= maxBytes that does not end inside a UTF-8 sequence.
size_t utf8CutLength(const char* s, size_t len, size_t maxBytes);

// Escapes src into dst and NUL-terminates. Returns the escaped length, or
// SIZE_MAX if dst (capacity dstCap including the NUL) is too small.
size_t escapeField(const char* src, size_t srcLen, char* dst, size_t dstCap);

// Unescapes buf[0..len) in place and returns the new length. A backslash not
// followed by 't', 'n' or '\\' is kept literally.
size_t unescapeField(char* buf, size_t len);

// Parses one due.tsv line (without its '\n') in place. buf must hold len + 1
// bytes. On success the Card's pointers point into buf. Returns false for a
// line with fewer than 3 fields, an invalid card_id, or len > kMaxLineBytes.
// The optional 5th field is `due`: decimal unix seconds, at most 10 digits;
// anything else there reads as 0 (due now). Fields past the 5th are ignored.
bool parseDueLine(char* buf, size_t len, Card& out);

// Formats "unix_time\tcard_id\tgood|again\n" into dst. Returns the length
// written (excluding the NUL), or 0 if cardId is invalid or dst is too small.
size_t formatGradeLine(char* dst, size_t dstCap, uint32_t unixTime, const char* cardId, bool good);

// Reads due.tsv forward one line at a time from a byte source, keeping only
// one line in memory. The caller seeks the source to startOffset first.
class LineReader {
 public:
  // Returns the next byte (0-255) or -1 at end of file.
  using ReadByteFn = int (*)(void* ctx);

  enum class Result { Card, Eof };

  LineReader(ReadByteFn readByte, void* ctx, uint32_t startOffset)
      : readByte(readByte), ctx(ctx), offset(startOffset), cardEnd(startOffset) {}

  // Advances to the next valid card, skipping (and counting) malformed lines.
  // A final line without '\n' is still a record. On Card, `card` stays valid
  // until the next call.
  Result next(Card& card);

  // Byte offset just past the last returned card's line (its '\n' included):
  // the offset of the next unseen card, to persist after grading.
  uint32_t lineEnd() const { return cardEnd; }
  // Byte offset where the last returned card's line starts.
  uint32_t lineStart() const { return cardStart; }
  // Byte offset of the reader itself (end of the last line consumed).
  uint32_t position() const { return offset; }
  uint32_t skipped() const { return skippedLines; }

 private:
  ReadByteFn readByte;
  void* ctx;
  uint32_t offset;
  uint32_t cardEnd;
  uint32_t cardStart = 0;
  uint32_t skippedLines = 0;
  char line[kMaxLineBytes + 1] = {};
};

}  // namespace ReviewTsv
