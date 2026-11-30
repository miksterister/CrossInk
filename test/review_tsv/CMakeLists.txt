add_executable(ReviewTsvTest
  ReviewTsvTest.cpp
  ${REPO_ROOT}/src/util/ReviewTsv.cpp
)
target_include_directories(ReviewTsvTest PRIVATE ${REPO_ROOT}/src/util)
target_link_libraries(ReviewTsvTest PRIVATE crosspoint_test_common GTest::gtest_main)
gtest_discover_tests(ReviewTsvTest)
