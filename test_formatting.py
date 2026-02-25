"""
Test script for Discord output formatting.
Run: python test_formatting.py
"""

# Import actual implementation from bot (avoids duplication)
from bot import clean_discord_output


# Test cases: (input, expected_output or expected_substring/checks)
TEST_CASES = [
    # (name, input, expected_contains, expected_not_contains)
    (
        "space before period",
        "This is a test . It has bad formatting .",
        "This is a test. It has bad formatting.",
        [" .", " ."],
    ),
    (
        "triple newlines",
        "Paragraph one.\n\n\n\nParagraph two.",
        "Paragraph one.\n\nParagraph two.",
        ["\n\n\n"],
    ),
    (
        "space before comma",
        "First item , second item , third .",
        "First item, second item, third.",
        [" ,", " ."],
    ),
    (
        "trailing spaces on lines",
        "Line one   \nLine two  \nLine three",
        "Line one\nLine two\nLine three",
        ["   \n", "  \n"],
    ),
    (
        "double spaces between words",
        "This  has   multiple    spaces .",
        "This has multiple spaces.",
        ["  ", "   ", "    ", " ."],
    ),
    (
        "bold on own line before period",
        "The key point is\n\n**important**\n\n.",
        "**important**.",
        ["**important**\n\n."],  # Should not have bold isolated on line before period
    ),
    (
        "mixed issues",
        "Hello world .  How are you ?\n\n\n\nI am fine .",
        "Hello world. How are you?\n\nI am fine.",
        [" .", " ?", "\n\n\n"],
    ),
    (
        "space after opening paren",
        "Example (  with spaces ) inside.",
        "Example (with spaces) inside.",
        ["( ", " )"],
    ),
    (
        "realistic Claude output",
        """The bot summarizes daily progress .


It uses **Claude** for generation .


Key features :
- Daily summaries
- Query command""",
        "The bot summarizes daily progress.\n\nIt uses **Claude** for generation.\n\nKey features:\n- Daily summaries\n- Query command",
        [" .", "\n\n\n", " :"],
    ),
]


def run_tests():
    passed = 0
    failed = 0
    for name, input_text, expected_contains, expected_not in TEST_CASES:
        result = clean_discord_output(input_text)
        ok = True
        if isinstance(expected_contains, str) and expected_contains not in result:
            ok = False
        for bad in expected_not:
            if bad in result:
                ok = False
                break
        if ok:
            passed += 1
            print(f"  PASS: {name}")
        else:
            failed += 1
            print(f"  FAIL: {name}")
            print(f"    Input:    {repr(input_text[:60])}...")
            print(f"    Output:   {repr(result[:80])}...")
            if isinstance(expected_contains, str):
                print(f"    Expected to contain: {repr(expected_contains[:60])}")
            print(f"    Expected NOT: {expected_not}")

    print(f"\n{passed} passed, {failed} failed")
    return failed == 0


if __name__ == "__main__":
    print("Testing clean_discord_output()...\n")
    success = run_tests()
    exit(0 if success else 1)
