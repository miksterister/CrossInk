#pragma once

// Words saved from the dictionary window for WordDex on the Mac. Appended as
// "<unix time or 0>\t<word>\t<book title>\t<author>\n" to PATH; the USB sync
// (tools/x4_sync.py) sends them to WordDex and removes the file.
namespace WordDexQueue {
constexpr char PATH[] = "/review/worddex.tsv";

bool add(const char* word, const char* title, const char* author);
}  // namespace WordDexQueue
