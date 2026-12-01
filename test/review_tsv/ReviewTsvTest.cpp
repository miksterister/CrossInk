#include <gtest/gtest.h>

#include <cstring>
#include <string>
#include <vector>

#include "ReviewTsv.h"

namespace {
using ReviewTsv::Card;
using ReviewTsv::LineReader;
using Result = LineReader::Result;

struct ByteSource {
  std::string bytes;
  size_t position = 0;

  static int read(void* context) {
    auto& source = *static_cast<ByteSource*>(context);
    if (source.position == source.bytes.size()) return -1;
    return static_cast<unsigned char>(source.bytes[source.position++]);
  }
};

TEST(ReviewTsv, EscapingRoundTripsAndProducesContractBytes) {
  const std::string plain = "tab\tline\nslash\\ café 世界";
  const std::string expected = "tab\\tline\\nslash\\\\ café 世界";
  std::vector<char> buffer(expected.size() + 1);
  ASSERT_EQ(ReviewTsv::escapeField(plain.data(), plain.size(), buffer.data(), buffer.size()), expected.size());
  EXPECT_STREQ(buffer.data(), expected.c_str());
  const size_t length = ReviewTsv::unescapeField(buffer.data(), expected.size());
  EXPECT_EQ(std::string(buffer.data(), length), plain);
}

TEST(ReviewTsv, UnknownEscapesAndTrailingBackslashStayLiteral) {
  std::string value = "a\\q\\r\\世界\\";
  const std::string expected = value;
  const size_t length = ReviewTsv::unescapeField(value.data(), value.size());
  EXPECT_EQ(value.substr(0, length), expected);
}

TEST(ReviewTsv, EscapeCapacityIncludesNullTerminator) {
  char buffer[3] = {};
  EXPECT_EQ(ReviewTsv::escapeField("\t", 1, buffer, 2), SIZE_MAX);
  EXPECT_EQ(ReviewTsv::escapeField("\t", 1, buffer, sizeof(buffer)), 2u);
  EXPECT_STREQ(buffer, "\\t");
  EXPECT_EQ(ReviewTsv::escapeField("", 0, buffer, 1), 0u);
  EXPECT_EQ(buffer[0], '\0');
  EXPECT_EQ(ReviewTsv::escapeField("", 0, buffer, 0), SIZE_MAX);
}

TEST(ReviewTsv, MissingAndEmptyHintsAreEmptyAndExtraFieldsAreIgnored) {
  for (const char* line : {"abc\tfront\tback", "abc\tfront\tback\t", "abc\tfront\tback\t\tignored"}) {
    SCOPED_TRACE(line);
    std::string buffer(line);
    Card card;
    ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
    EXPECT_STREQ(card.id, "abc");
    EXPECT_STREQ(card.front, "front");
    EXPECT_STREQ(card.back, "back");
    EXPECT_STREQ(card.hint, "");
  }
  std::string buffer = "abc\ta\\tb\tc\\nd\th\\\\i\tignored";
  Card card;
  ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
  EXPECT_STREQ(card.front, "a\tb");
  EXPECT_STREQ(card.back, "c\nd");
  EXPECT_STREQ(card.hint, "h\\i");
}

TEST(ReviewTsv, ParsesOneToTenDecimalDueDigitsWithinUint32Range) {
  struct DueCase {
    const char* text;
    uint32_t expected;
  };
  for (const DueCase& value : {DueCase{"0", 0u},
                               {"7", 7u},
                               {"12", 12u},
                               {"123", 123u},
                               {"1234", 1234u},
                               {"12345", 12345u},
                               {"123456", 123456u},
                               {"1234567", 1234567u},
                               {"12345678", 12345678u},
                               {"123456789", 123456789u},
                               {"1700000000", 1700000000u},
                               {"0000000007", 7u},
                               {"4294967295", 4294967295u}}) {
    SCOPED_TRACE(value.text);
    std::string buffer = std::string("abc\tfront\tback\thint\t") + value.text;
    Card card;
    ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
    EXPECT_EQ(card.due, value.expected);
    EXPECT_STREQ(card.id, "abc");
    EXPECT_STREQ(card.front, "front");
    EXPECT_STREQ(card.back, "back");
    EXPECT_STREQ(card.hint, "hint");
  }
}

TEST(ReviewTsv, InvalidOrEmptyDueResetsToZeroWithoutRejectingCard) {
  for (const char* due : {"", "00000000000", "12345678901", "12a4", "-5", " 7", "7 ", "+7", "1.5", "4294967296",
                          "9999999999", "\\t", "７"}) {
    SCOPED_TRACE(due);
    std::string buffer = std::string("abc\tfront\tback\thint\t") + due;
    Card card;
    card.due = 123u;
    ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
    EXPECT_EQ(card.due, 0u);
    EXPECT_STREQ(card.hint, "hint");
  }
}

TEST(ReviewTsv, FifthFieldKeepsHintSeparateIncludingEmptyHint) {
  for (const char* hint : {"", "hint"}) {
    SCOPED_TRACE(hint);
    std::string buffer = std::string("abc\tfront\tback\t") + hint + "\t1700000000";
    Card card;
    ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
    EXPECT_STREQ(card.hint, hint);
    EXPECT_EQ(card.due, 1700000000u);
  }
}

TEST(ReviewTsv, FieldsAfterDueAreIgnored) {
  for (const char* suffix : {"\t", "\t9999999999", "\tignored\t7\tmore"}) {
    SCOPED_TRACE(suffix);
    std::string buffer = std::string("abc\ta\\tb\tc\\nd\th\\\\i\t1700000000") + suffix;
    Card card;
    ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
    EXPECT_STREQ(card.id, "abc");
    EXPECT_STREQ(card.front, "a\tb");
    EXPECT_STREQ(card.back, "c\nd");
    EXPECT_STREQ(card.hint, "h\\i");
    EXPECT_EQ(card.due, 1700000000u);
  }
}

TEST(ReviewTsv, LegacyThreeAndFourFieldsResetDueToZero) {
  for (const char* suffix : {"", "\t", "\thint"}) {
    SCOPED_TRACE(suffix);
    std::string buffer = std::string("abc\ta\\tb\tc\\nd") + suffix;
    Card card;
    card.due = 123u;
    ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
    EXPECT_STREQ(card.id, "abc");
    EXPECT_STREQ(card.front, "a\tb");
    EXPECT_STREQ(card.back, "c\nd");
    EXPECT_STREQ(card.hint, std::string(suffix) == "\thint" ? "hint" : "");
    EXPECT_EQ(card.due, 0u);
  }
}

TEST(ReviewTsv, LineStartTracksCardBytesAfterSkippedLinesAndNonZeroStart) {
  const std::string prefix = "previous\t世界\tback\n";
  const std::string malformed = "bad\n\n";
  const std::string first = "first\tcafé\tback\thint\t7\n";
  const std::string overlong = std::string(ReviewTsv::kMaxLineBytes + 1, 'x') + "\n";
  const std::string second = "second\tf\tb\n";
  for (bool resume : {false, true}) {
    SCOPED_TRACE(resume);
    const size_t start = resume ? prefix.size() : 0;
    ByteSource source{(resume ? prefix : "") + malformed + first + overlong + second, start};
    LineReader reader(ByteSource::read, &source, static_cast<uint32_t>(start));
    Card card;
    ASSERT_EQ(reader.next(card), Result::Card);
    EXPECT_STREQ(card.id, "first");
    EXPECT_EQ(reader.lineStart(), start + malformed.size());
    EXPECT_EQ(reader.lineEnd(), start + malformed.size() + first.size());
    EXPECT_EQ(reader.skipped(), 2u);
    ASSERT_EQ(reader.next(card), Result::Card);
    EXPECT_STREQ(card.id, "second");
    EXPECT_EQ(reader.lineStart(), start + malformed.size() + first.size() + overlong.size());
    EXPECT_EQ(reader.lineEnd(), source.bytes.size());
    EXPECT_EQ(reader.skipped(), 3u);
    EXPECT_EQ(reader.next(card), Result::Eof);
  }
}

TEST(ReviewTsv, CountsEachMalformedLineBetweenGoodCards) {
  const std::vector<std::string> malformed = {"only\ttwo", "a b\tf\tb", "é\tf\tb", std::string(65, 'a') + "\tf\tb", ""};
  for (const auto& bad : malformed) {
    SCOPED_TRACE(bad);
    ByteSource source{"first\tf\tb\n" + bad + "\nsecond\tf\tb\n"};
    LineReader reader(ByteSource::read, &source, 0);
    Card card;
    ASSERT_EQ(reader.next(card), Result::Card);
    EXPECT_STREQ(card.id, "first");
    EXPECT_EQ(reader.skipped(), 0u);
    ASSERT_EQ(reader.next(card), Result::Card);
    EXPECT_STREQ(card.id, "second");
    EXPECT_EQ(reader.skipped(), 1u);
    EXPECT_EQ(reader.lineEnd(), source.bytes.size());
    EXPECT_EQ(reader.next(card), Result::Eof);
    EXPECT_EQ(reader.skipped(), 1u);
  }
}

TEST(ReviewTsv, SkippedCountAccumulatesAcrossCalls) {
  ByteSource source{"bad\na\tf\tb\n\nbad\nb\tf\tb\n"};
  LineReader reader(ByteSource::read, &source, 0);
  Card card;
  ASSERT_EQ(reader.next(card), Result::Card);
  EXPECT_EQ(reader.skipped(), 1u);
  ASSERT_EQ(reader.next(card), Result::Card);
  EXPECT_STREQ(card.id, "b");
  EXPECT_EQ(reader.skipped(), 3u);
}

TEST(ReviewTsv, Accepts1024BytesSkips1025AndRecoversAbsoluteOffset) {
  const std::string accepted = "a\t" + std::string(510, 'f') + "\t" + std::string(511, 'b');
  const std::string rejected = accepted + "b";
  ASSERT_EQ(accepted.size(), 1024u);
  ASSERT_EQ(rejected.size(), 1025u);
  ByteSource source{accepted + "\n" + rejected + "\nafter\tf\tb\n"};
  LineReader reader(ByteSource::read, &source, 0);
  Card card;
  ASSERT_EQ(reader.next(card), Result::Card);
  EXPECT_STREQ(card.id, "a");
  EXPECT_EQ(reader.lineEnd(), 1025u);
  ASSERT_EQ(reader.next(card), Result::Card);
  EXPECT_STREQ(card.id, "after");
  EXPECT_EQ(reader.skipped(), 1u);
  EXPECT_EQ(reader.lineEnd(), source.bytes.size());
  EXPECT_EQ(reader.position(), source.bytes.size());
  EXPECT_EQ(reader.next(card), Result::Eof);

  std::string buffer = rejected;
  EXPECT_FALSE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
}

TEST(ReviewTsv, FinalUnterminatedLineIsARecord) {
  ByteSource source{"abc\tcafé\tback"};
  LineReader reader(ByteSource::read, &source, 0);
  Card card;
  ASSERT_EQ(reader.next(card), Result::Card);
  EXPECT_STREQ(card.id, "abc");
  EXPECT_STREQ(card.front, "café");
  EXPECT_EQ(reader.lineStart(), 0u);
  EXPECT_EQ(reader.lineEnd(), source.bytes.size());
  EXPECT_EQ(reader.skipped(), 0u);
  EXPECT_EQ(reader.next(card), Result::Eof);
}

TEST(ReviewTsv, EmptyFileImmediatelyReturnsEof) {
  ByteSource source{""};
  LineReader reader(ByteSource::read, &source, 0);
  Card card;
  EXPECT_EQ(reader.next(card), Result::Eof);
  EXPECT_EQ(reader.skipped(), 0u);
  EXPECT_EQ(reader.lineEnd(), 0u);
  EXPECT_EQ(reader.position(), 0u);
}

TEST(ReviewTsv, ResumeStartsAtSavedByteAndKeepsOffsetsAbsolute) {
  const std::string first = "first\t世界\tback\n";
  const std::string second = "second\tfront\tback\n";
  ByteSource source{first + second + "third\tf\tb\n"};
  LineReader initial(ByteSource::read, &source, 0);
  Card card;
  ASSERT_EQ(initial.next(card), Result::Card);
  const uint32_t saved = initial.lineEnd();
  ASSERT_EQ(saved, first.size());
  source.position = saved;  // The caller, rather than LineReader, seeks the source.
  LineReader resumed(ByteSource::read, &source, saved);
  ASSERT_EQ(resumed.next(card), Result::Card);
  EXPECT_STREQ(card.id, "second");
  EXPECT_EQ(resumed.lineStart(), saved);
  EXPECT_EQ(resumed.lineEnd(), first.size() + second.size());
  EXPECT_EQ(resumed.position(), first.size() + second.size());
  EXPECT_EQ(resumed.skipped(), 0u);
}

TEST(ReviewTsv, LongFieldsAreCutAtUtf8BoundariesAfterUnescaping) {
  std::string unicode;
  for (int i = 0; i < 171; ++i) unicode += "界";
  for (int field = 0; field < 3; ++field) {
    SCOPED_TRACE(field);
    std::vector<std::string> fields = {"front", "back", "hint"};
    fields[field] = unicode;
    std::string buffer = "abc\t" + fields[0] + "\t" + fields[1] + "\t" + fields[2];
    Card card;
    ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
    const char* actual[] = {card.front, card.back, card.hint};
    EXPECT_EQ(std::strlen(actual[field]), 510u);
    EXPECT_EQ(std::string(actual[field]), unicode.substr(0, 510));
    for (int other = 0; other < 3; ++other) {
      if (other != field) EXPECT_EQ(std::string(actual[other]), fields[other]);
    }
  }
  // The raw field is 600 bytes, but its decoded value is only 300 bytes.
  std::string escaped;
  for (int i = 0; i < 300; ++i) escaped += "\\t";
  std::string buffer = "abc\t" + escaped + "\tback";
  Card card;
  ASSERT_TRUE(ReviewTsv::parseDueLine(buffer.data(), buffer.size(), card));
  EXPECT_EQ(std::string(card.front), std::string(300, '\t'));
}

TEST(ReviewTsv, FormatsExactGradeLinesAndRejectsInvalidIds) {
  char buffer[ReviewTsv::kMaxGradeLineBytes];
  for (bool good : {false, true}) {
    const std::string expected = good ? "1700000000\tabc\tgood\n" : "1700000000\tabc\tagain\n";
    EXPECT_EQ(ReviewTsv::formatGradeLine(buffer, sizeof(buffer), 1700000000, "abc", good), expected.size());
    EXPECT_STREQ(buffer, expected.c_str());
  }
  EXPECT_EQ(ReviewTsv::formatGradeLine(buffer, sizeof(buffer), 0, "abc", false), 12u);
  EXPECT_STREQ(buffer, "0\tabc\tagain\n");
  for (const std::string& id : {std::string(""), std::string("a b"), std::string("é"), std::string(65, 'a')}) {
    EXPECT_EQ(ReviewTsv::formatGradeLine(buffer, sizeof(buffer), 1700000000, id.c_str(), true), 0u);
  }
  const std::string expected = "1700000000\tabc\tgood\n";
  EXPECT_EQ(ReviewTsv::formatGradeLine(buffer, expected.size(), 1700000000, "abc", true), 0u);
  EXPECT_EQ(ReviewTsv::formatGradeLine(buffer, expected.size() + 1, 1700000000, "abc", true), expected.size());
}

TEST(ReviewTsv, CardIdEdges) {
  for (const std::string& id : {std::string("a"), std::string("AZaz09_-"), std::string(64, 'Z')}) {
    EXPECT_TRUE(ReviewTsv::isValidCardId(id.data(), id.size())) << id;
  }
  for (const std::string& id :
       {std::string(""), std::string(65, 'Z'), std::string("a b"), std::string("é"), std::string("a.b"),
        std::string("a/b"), std::string("a\tb"), std::string("a\nb"), std::string("a\0b", 3)}) {
    EXPECT_FALSE(ReviewTsv::isValidCardId(id.data(), id.size()));
  }
  EXPECT_TRUE(ReviewTsv::isValidCardId("abc!", 3));  // The supplied length is authoritative.
}

TEST(ReviewTsv, Utf8CutLengthEdges) {
  EXPECT_EQ(ReviewTsv::utf8CutLength("", 0, 512), 0u);
  EXPECT_EQ(ReviewTsv::utf8CutLength("abc", 3, 0), 0u);
  EXPECT_EQ(ReviewTsv::utf8CutLength("abc", 3, 2), 2u);
  EXPECT_EQ(ReviewTsv::utf8CutLength("abc", 3, 9), 3u);
  const std::string value = "aé界😀z";
  const size_t expected[] = {0, 1, 1, 3, 3, 3, 6, 6, 6, 6, 10, 11};
  for (size_t limit = 0; limit < sizeof(expected) / sizeof(expected[0]); ++limit) {
    EXPECT_EQ(ReviewTsv::utf8CutLength(value.data(), value.size(), limit), expected[limit]) << limit;
  }
  EXPECT_EQ(ReviewTsv::utf8CutLength(value.data(), value.size(), 100), value.size());
}
}  // namespace
