/// Purpose: Display-case normalization for Simkuliah course names.
/// Data & Logic Flow: Pure string helper applied at render points; models keep the raw Simkuliah value.
/// Key Components: courseTitleCase

/// Render an ALL-CAPS Simkuliah course name in title case.
///
/// Simkuliah publishes course names uppercased ("PRAKTIKUM BIG DATA"), which
/// wastes horizontal space in cards and dialogs. Words containing digits
/// (course codes like `SINF6087`) and words with internal capitals ("IoT")
/// are kept verbatim so codes and abbreviations survive.
String courseTitleCase(String input) {
  String caseWord(String word) {
    if (word.isEmpty) return word;
    for (final code in word.codeUnits) {
      if (code >= 0x30 && code <= 0x39) {
        return word; // contains a digit: course code or numbered label
      }
    }
    final isAllCaps = word.toUpperCase() == word && word.toLowerCase() != word;
    if (!isAllCaps) {
      // Mixed-case word: keep it when it carries internal capitals ("IoT",
      // "McDonald"); the acronym shape is intentional.
      for (var i = 1; i < word.length; i++) {
        final ch = word[i];
        if (ch.toUpperCase() == ch && ch.toLowerCase() != ch) {
          return word;
        }
      }
    }
    return word[0].toUpperCase() + word.substring(1).toLowerCase();
  }

  // Hyphenated tokens ("DASAR-DASAR") case each segment so the second
  // segment is not swallowed by the first word's capital.
  String caseHyphenated(String word) => word
      .split('-')
      .map((part) => part.isEmpty ? part : caseWord(part))
      .join('-');

  return input.split(' ').map(caseHyphenated).join(' ');
}
