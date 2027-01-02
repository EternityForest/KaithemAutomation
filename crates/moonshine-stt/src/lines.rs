// SPDX-License-Identifier: GPL-3.0-or-later
//! Decides which transcript lines are news.
//!
//! Every poll returns the whole transcript so far, including lines finished
//! long ago.  A final can trigger a cue, so each line must produce exactly one.

/// Remembers what was already sent.  Line ids only ever increase, and lines
/// finish in order, so the newest finished id covers all the older ones.
#[derive(Default)]
pub(crate) struct LineTracker {
    last_final: Option<u64>,
    last_partial: Option<(u64, String)>,
}

impl LineTracker {
    /// The event type to send for this line, or `None` if it is not news.
    pub(crate) fn event(&mut self, id: u64, text: &str, complete: bool) -> Option<&'static str> {
        let text = text.trim();
        if text.is_empty() || self.last_final.is_some_and(|last| id <= last) {
            return None;
        }
        if complete {
            self.last_final = Some(id);
            return Some("final");
        }
        let unchanged = matches!(&self.last_partial, Some((i, t)) if *i == id && t == text);
        if unchanged {
            return None;
        }
        self.last_partial = Some((id, text.to_string()));
        Some("partial")
    }
}

#[cfg(test)]
mod tests {
    use super::LineTracker;

    #[test]
    fn old_lines_are_never_sent_again() {
        let mut lines = LineTracker::default();
        for id in 0..200 {
            assert_eq!(lines.event(id, "go", true), Some("final"));
            for old in 0..=id {
                assert_eq!(lines.event(old, "go", true), None);
            }
        }
    }

    #[test]
    fn final_is_sent_when_text_matches_last_partial() {
        let mut lines = LineTracker::default();
        assert_eq!(lines.event(1, "lights", false), Some("partial"));
        assert_eq!(lines.event(1, " lights ", false), None);
        assert_eq!(lines.event(1, "lights on", false), Some("partial"));
        assert_eq!(lines.event(1, "lights on", true), Some("final"));
        assert_eq!(lines.event(1, "lights on", true), None);
    }

    #[test]
    fn same_words_twice_are_two_finals() {
        let mut lines = LineTracker::default();
        assert_eq!(lines.event(1, "go", true), Some("final"));
        assert_eq!(lines.event(2, "  ", true), None);
        assert_eq!(lines.event(3, "go", true), Some("final"));
    }
}
