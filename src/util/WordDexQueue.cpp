#include "WordDexQueue.h"

#include <HalStorage.h>
#include <Logging.h>
#include <TrustedTime.h>

#include <cinttypes>
#include <cstdio>

namespace {
// Copies src into dst at *len as one TSV field: tabs and newlines become spaces.
void appendField(char* dst, size_t cap, size_t* len, const char* src) {
  for (const char* p = src ? src : ""; *p && *len + 1 < cap; ++p) {
    dst[(*len)++] = (*p == '\t' || *p == '\n' || *p == '\r') ? ' ' : *p;
  }
}
}  // namespace

bool WordDexQueue::add(const char* word, const char* title, const char* author) {
  if (!word || !*word) return false;
  // ponytail: 512 bytes on the stack; an over-long title is cut (the Mac decodes leniently).
  char line[512];
  size_t len = static_cast<size_t>(snprintf(line, sizeof(line), "%" PRId64 "\t", trustedtime::trustedNow()));
  appendField(line, sizeof(line) - 3, &len, word);
  line[len++] = '\t';
  appendField(line, sizeof(line) - 2, &len, title);
  line[len++] = '\t';
  appendField(line, sizeof(line) - 1, &len, author);
  line[len++] = '\n';

  // A reset mid-append can leave a fragment without '\n': end it so this word stays a line of its own.
  bool needNewline = false;
  HalFile probe;
  if (Storage.openFileForRead("WDEX", PATH, probe)) {
    const size_t size = probe.fileSize();
    needNewline = size > 0 && probe.seek(size - 1) && probe.read() != '\n';
    probe.close();
  }
  if (!Storage.ensureDirectoryExists("/review")) {
    LOG_ERR("WDEX", "Cannot create /review");
    return false;
  }
  HalFile f = Storage.open(PATH, O_WRONLY | O_CREAT | O_AT_END);
  if (!f) {
    LOG_ERR("WDEX", "Cannot open %s", PATH);
    return false;
  }
  const bool ok = (!needNewline || f.write("\n", 1) == 1) && f.write(line, len) == len && f.sync();
  const bool closed = f.close();
  if (!ok || !closed) LOG_ERR("WDEX", "Failed to append to %s", PATH);
  return ok && closed;
}
