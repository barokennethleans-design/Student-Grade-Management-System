function runMco2UnitTests() {
  const results = [];

  function assertTest(name, condition, details) {
    results.push({ name, passed: Boolean(condition), details });
  }

  const qParsed = parseScoreList("85, 90, 78, 92");
  assertTest(
    "parseScoreList parses valid comma-separated scores",
    qParsed.valid && qParsed.scores.length === 4 && qParsed.scores[2] === 78,
    `Got: ${JSON.stringify(qParsed)}`
  );

  const invalidScore = parseScoreList("85, 105, 90");
  assertTest(
    "parseScoreList rejects out-of-range score > 100",
    !invalidScore.valid,
    `Reason: ${invalidScore.reason}`
  );

  const dropped = applyDropLowestQuiz([70, 90, 88, 92], true);
  assertTest(
    "applyDropLowestQuiz drops lowest quiz when 2+ scores exist",
    dropped.length === 3 && !dropped.includes(70),
    `Effective quizzes: [${dropped.join(", ")}]`
  );

  const weighted = computeWeightedGrade(90, 92.33, 89, 93);
  assertTest(
    "computeWeightedGrade applies 30/20/20/30 weights",
    weighted === 91.17,
    `Expected 91.17, got ${weighted}`
  );

  assertTest(
    "toEquivalent and toRemark return expected values for passing and failing grades",
    toEquivalent(91.17) === "1.50" && toRemark(91.17) === "Passed" && toRemark(72.6) === "Failed",
    "Checked 91.17 (Passed, 1.50) and 72.6 (Failed)"
  );

  const ranked = rankStudentsBubbleSort([
    { name: "Jose Reyes", gradePercent: 72.6 },
    { name: "Angela Cruz", gradePercent: 95.55 },
    { name: "Maria Santos", gradePercent: 91.17 }
  ]);
  assertTest(
    "rankStudentsBubbleSort ranks highest grade first",
    ranked[0].name === "Angela Cruz" && ranked[0].rank === 1 && ranked[2].rank === 3,
    `Order: ${ranked.map((r) => `${r.rank}.${r.name}`).join(", ")}`
  );

  const stats = computeClassStatistics(ranked);
  assertTest(
    "computeClassStatistics calculates count, highest, lowest, and pass/fail counts",
    stats.count === 3 && stats.highest === 95.55 && stats.lowest === 72.6 && stats.passed === 2 && stats.failed === 1,
    `Stats: ${JSON.stringify(stats)}`
  );

  return results;
}