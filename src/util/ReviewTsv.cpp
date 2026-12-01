#include "ReviewTsv.h"

#include <cstdint>
#include <cstdio>
#include <cstring>

namespace ReviewTsv {

bool isValidCardId(const char* s, size_t len) {
  if (!s || len == 0 || len > kMaxIdBytes) return false;
  for (size_t i = 0; i < len; ++i) {
    const char c = s[i];
    const bool ok = (c >= 'A' && c <= 'Z') || (c >= 'a' && c <= 'z') || (c >= '0' && c <= '9') || c == '_' || c == '-';
    if (!ok) return false;
  }
  return true;
}

size_t utf8CutLength(const char* s, size_t len, size_t maxBytes) {
  if (len <= maxBytes) return len;
  size_t cut = maxBytes;
  // Back off while the first dropped byte is a continuation byte (10xxxxxx).
  while (cut > 0 && (static_cast<unsigned char>(s[cut]) & 0xC0) == 0x80) --cut;
  return cut;
}

size_t escapeField(const char* src, size_t srcLen, char* dst, size_t dstCap) {
  size_t out = 0;
  for (size_t i = 0; i < srcLen; ++i) {
    const char c = src[i];
    const char esc = c == '\t' ? 't' : c == '\n' ? 'n' : c == '\\' ? '\\' : 0;
    const size_t need = esc ? 2 : 1;
    if (out + need >= dstCap) return SIZE_MAX;
    if (esc) {
      dst[out++] = '\\';
      dst[out++] = esc;
    } else {
      dst[out++] = c;
    }
  }
  if (out >= dstCap) return SIZE_MAX;
  dst[out] = '\0';
  return out;
}

size_t unescapeField(char* buf, size_t len) {
  size_t out = 0;
  for (size_t i = 0; i < len; ++i) {
    if (buf[i] == '\\' && i + 1 < len) {
      const char n = buf[i + 1];
      if (n == 't' || n == 'n' || n == '\\') {
        buf[out++] = n == 't' ? '\t' : n == 'n' ? '\n' : '\\';
        ++i;
        continue;
      }
    }
    buf[out++] = buf[i];
  }
  return out;
}

bool parseDueLine(char* buf, size_t len, Card& out) {
  if (!buf || len > kMaxLineBytes) return false;
  buf[len] = '\0';

  // Split on literal tabs; escaped tabs are "\t" so they never match here.
  char* fields[5] = {};
  size_t lengths[5] = {};
  int count = 0;
  size_t start = 0;
  for (size_t i = 0; i <= len && count < 5; ++i) {
    if (i == len || buf[i] == '\t') {
      fields[count] = buf + start;
      lengths[count] = i - start;
      ++count;
      start = i + 1;
    }
  }
  if (count < 3 || !isValidCardId(fields[0], lengths[0])) return false;

  // Unescaping only shrinks a field, so each stays inside its own span and
  // its terminating NUL lands on (or before) the tab that followed it.
  for (int f = 0; f < count; ++f) {
    size_t n = unescapeField(fields[f], lengths[f]);
    n = utf8CutLength(fields[f], n, kMaxFieldBytes);
    fields[f][n] = '\0';
  }
  out.id = fields[0];
  out.front = fields[1];
  out.back = fields[2];
  out.hint = count >= 4 ? fields[3] : "";
  out.due = 0;
  if (count == 5 && lengths[4] > 0 && lengths[4] <= 10) {
    uint64_t due = 0;
    bool digits = true;
    for (size_t i = 0; i < lengths[4]; ++i) {
      const char c = fields[4][i];
      digits = digits && c >= '0' && c <= '9';
      due = due * 10 + static_cast<uint64_t>(c - '0');
    }
    if (digits && due <= UINT32_MAX) out.due = static_cast<uint32_t>(due);
  }
  return true;
}

size_t formatGradeLine(char* dst, size_t dstCap, uint32_t unixTime, const char* cardId, bool good) {
  if (!dst || !cardId || !isValidCardId(cardId, strlen(cardId))) return 0;
  const int n =
      snprintf(dst, dstCap, "%lu\t%s\t%s\n", static_cast<unsigned long>(unixTime), cardId, good ? "good" : "again");
  if (n <= 0 || static_cast<size_t>(n) >= dstCap) return 0;
  return static_cast<size_t>(n);
}

LineReader::Result LineReader::next(Card& card) {
  for (;;) {
    const uint32_t begin = offset;
    size_t len = 0;
    bool tooLong = false;
    bool sawAny = false;
    int c;
    while ((c = readByte(ctx)) >= 0) {
      sawAny = true;
      ++offset;
      if (c == '\n') {
        break;
      }
      if (len < kMaxLineBytes) {
        line[len++] = static_cast<char>(c);
      } else {
        tooLong = true;  // keep consuming to the end of the line
      }
    }
    if (!sawAny) return Result::Eof;
    // A final line without '\n' is still a record.

    if (!tooLong && parseDueLine(line, len, card)) {
      cardStart = begin;
      cardEnd = offset;
      return Result::Card;
    }
    ++skippedLines;
  }
}

}  // namespace ReviewTsv
