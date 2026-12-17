// SPDX-License-Identifier: GPL-3.0-or-later
/**
 * Playwright reporter for the test runner.
 *
 * Prints a list-style console summary, and appends one JSON line
 * per *completed spec file* to $KAITHEM_REPORTLOG_FILE (a /dev/shm
 * path set by the runner, per session).  A file is "done" when its
 * last test ends.  The runner tails that file and flips each
 * spec's node status live, instead of waiting for process exit.
 *
 * Event: {"type":"file_done","file":"playwright/x.spec.ts",
 *         "passed":bool,"outcome":"passed"|"failed"|"skipped",
 *         "passedCount":n,"failedCount":n,"skippedCount":n}
 */
import { appendFileSync } from 'node:fs';

import type {
  FullConfig,
  FullResult,
  Reporter,
  Suite,
  TestCase,
} from '@playwright/test/reporter';

interface FileCounts {
  total: number;
  finished: number;
  passed: number;
  failed: number;
  skipped: number;
}

export default class StatusReporter implements Reporter {
  private files = new Map<string, FileCounts>();

  onBegin(_config: FullConfig, suite: Suite): void {
    for (const test of suite.allTests()) {
      const file = test.location.file;
      const entry =
        this.files.get(file) ??
        { total: 0, finished: 0, passed: 0, failed: 0, skipped: 0 };
      entry.total += 1;
      this.files.set(file, entry);
    }
    // eslint-disable-next-line no-console
    console.log(
      `\nRunning ${suite.allTests().length} tests using 1 worker\n`,
    );
  }

  onTestEnd(test: TestCase): void {
    const file = test.location.file;
    const entry =
      this.files.get(file) ??
      { total: 0, finished: 0, passed: 0, failed: 0, skipped: 0 };
    entry.finished += 1;
    const outcome = test.outcome();
    let mark = '✘';
    if (outcome === 'expected' || outcome === 'flaky') {
      entry.passed += 1;
      mark = '✓';
    } else if (outcome === 'skipped') {
      entry.skipped += 1;
      mark = '-';
    } else {
      entry.failed += 1;
    }
    this.files.set(file, entry);
    // eslint-disable-next-line no-console
    console.log(
      `  ${mark} ${file}:${test.location.line} › ${test.title}`,
    );
    if (entry.total > 0 && entry.finished >= entry.total) {
      this.emitFileDone(file, entry);
    }
  }

  onEnd(result: FullResult): void {
    // Flush any file that never reached its total (e.g. worker died).
    for (const [file, entry] of this.files) {
      if (entry.finished < entry.total) {
        this.emitFileDone(file, entry);
      }
    }
    // eslint-disable-next-line no-console
    console.log(`\n${result.status === 'passed' ? '✓' : '✘'} ${result.status}`);
  }

  private emitFileDone(file: string, entry: FileCounts): void {
    const outcome =
      entry.failed > 0
        ? 'failed'
        : entry.passed === 0 && entry.skipped > 0
          ? 'skipped'
          : 'passed';
    const reportFile = process.env.KAITHEM_REPORTLOG_FILE;
    if (!reportFile) {
      return;
    }
    try {
      appendFileSync(
        reportFile,
        `${JSON.stringify({
          type: 'file_done',
          file,
          passed: outcome !== 'failed',
          outcome,
          passedCount: entry.passed,
          failedCount: entry.failed,
          skippedCount: entry.skipped,
        })}\n`,
      );
    } catch {
      // Reporting must never fail the test run.
    }
  }
}
