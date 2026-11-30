//! SIEVE (Zhang et al., NSDI 2024, Algorithm 1): one queue, new pages at the
//! head, a visited bit per page. A hit only sets the bit; the page does not
//! move. To evict, a hand walks from the tail towards the head, clearing set
//! bits, and evicts the first page whose bit is clear; it then rests on that
//! page's neighbour towards the head, and wraps to the tail past the head.
//!
//! Here, not in the paper: the pinned page is passed over with its bit left
//! as it is, and a page read ahead is not used until its first hit, which
//! sets no bit.

use super::list::FrameList;
use super::{Ctx, FrameState, Log, Note, Policy, Why};
use crate::FrameIdx;

pub struct Sieve {
    /// Front = head (newest), back = tail (oldest).
    queue: FrameList,
    visited: Vec<bool>,
    /// Read ahead and not yet used.
    unused: Vec<bool>,
    /// Where the next eviction starts; None = the tail.
    hand: Option<FrameIdx>,
}

impl Sieve {
    pub fn new(frames: usize) -> Self {
        Self {
            queue: FrameList::new(frames),
            visited: vec![false; frames],
            unused: vec![false; frames],
            hand: None,
        }
    }

    /// One step of the hand towards the head, wrapping to the tail.
    fn step(&self, at: FrameIdx) -> FrameIdx {
        self.queue
            .prev(at)
            .or(self.queue.back())
            .expect("queue is not empty")
    }
}

impl Policy for Sieve {
    fn on_hit(&mut self, frame: FrameIdx, _ctx: Ctx, log: &mut Log) {
        if std::mem::take(&mut self.unused[frame]) {
            log.push(Note::FirstUse { frame });
        } else if !self.visited[frame] {
            self.visited[frame] = true;
            log.push(Note::Counted {
                frame,
                from: 0,
                to: 1,
            });
        }
    }

    fn on_load(&mut self, frame: FrameIdx, _ctx: Ctx, _log: &mut Log) {
        self.visited[frame] = false;
        self.unused[frame] = false;
        self.queue.push_front(frame);
    }

    fn on_read_ahead(&mut self, frame: FrameIdx, ctx: Ctx, log: &mut Log) {
        self.on_load(frame, ctx, log);
        self.unused[frame] = true;
    }

    fn victim(&mut self, _ctx: Ctx, pinned: Option<FrameIdx>, log: &mut Log) -> FrameIdx {
        let mut at = self
            .hand
            .or(self.queue.back())
            .expect("pool is full, so the queue is not empty");
        // Every bit is clear after one lap, so a victim turns up within two.
        for _ in 0..=2 * self.queue.len() {
            if Some(at) == pinned {
                at = self.step(at);
            } else if self.visited[at] {
                self.visited[at] = false;
                log.push(Note::Swept {
                    frame: at,
                    from: 1,
                    to: 0,
                });
                at = self.step(at);
            } else {
                self.hand = self.queue.prev(at);
                self.queue.remove(at);
                log.push(Note::Evict {
                    frame: at,
                    why: Why::NotVisited,
                });
                return at;
            }
        }
        panic!("pool has an unpinned frame")
    }

    fn state(&self, frame: FrameIdx) -> FrameState {
        FrameState::Sieve {
            visited: self.visited[frame],
            rank: self.queue.behind(frame),
        }
    }

    fn hand(&self) -> Option<FrameIdx> {
        self.hand.or(self.queue.back())
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::policy::test_util::{at, log};

    /// Frames 0..n loaded in order, so frame 0 is the tail.
    fn filled(n: usize) -> Sieve {
        let mut p = Sieve::new(n);
        let mut l = log();
        for f in 0..n {
            p.on_load(f, at(f, 0), &mut l);
        }
        p
    }

    fn evict(p: &mut Sieve, pinned: Option<FrameIdx>) -> FrameIdx {
        p.victim(at(99, 1), pinned, &mut log())
    }

    #[test]
    fn a_hit_sets_the_bit_and_does_not_move_the_page() {
        let mut p = filled(4);
        p.on_hit(0, at(4, 1), &mut log());
        assert_eq!(
            p.state(0),
            FrameState::Sieve {
                visited: true,
                rank: 0
            }
        );
    }

    #[test]
    fn the_hand_clears_bits_from_the_tail_and_evicts_the_first_clear_page() {
        let mut p = filled(4);
        for f in [0, 1] {
            p.on_hit(f, at(4, 1), &mut log());
        }
        let mut l = log();
        assert_eq!(p.victim(at(5, 1), None, &mut l), 2);
        assert_eq!(
            l.take(),
            [
                Note::Swept {
                    frame: 0,
                    from: 1,
                    to: 0
                },
                Note::Swept {
                    frame: 1,
                    from: 1,
                    to: 0
                },
                Note::Evict {
                    frame: 2,
                    why: Why::NotVisited
                },
            ]
        );
        // The hand rests on the evicted page's neighbour towards the head.
        assert_eq!(p.hand(), Some(3));
        p.on_load(2, at(6, 1), &mut log()); // a new page goes in at the head
        assert_eq!(evict(&mut p, None), 3);
        assert_eq!(p.hand(), Some(2), "the new page at the head is next");
        assert_eq!(evict(&mut p, None), 2);
        assert_eq!(
            p.hand(),
            Some(0),
            "past the head the hand wraps to the tail"
        );
        assert_eq!(evict(&mut p, None), 0, "whose bit the first sweep cleared");
    }

    #[test]
    fn when_every_bit_is_set_the_hand_laps_and_evicts_where_it_started() {
        let mut p = filled(3);
        for f in 0..3 {
            p.on_hit(f, at(3, 1), &mut log());
        }
        assert_eq!(evict(&mut p, None), 0);
    }

    #[test]
    fn the_pinned_page_is_passed_over_and_keeps_its_bit() {
        let mut p = filled(3);
        p.on_hit(0, at(3, 1), &mut log());
        p.on_hit(1, at(3, 1), &mut log());
        assert_eq!(evict(&mut p, Some(1)), 2);
        assert!(!p.visited[0], "swept");
        assert!(p.visited[1], "passed over, bit kept");
        let mut p = filled(1);
        p.on_hit(0, at(1, 1), &mut log());
        assert_eq!(evict(&mut p, None), 0, "a pool of one frame still evicts");
    }

    #[test]
    fn a_page_read_ahead_sets_no_bit_on_its_first_use() {
        let mut p = Sieve::new(2);
        let mut l = log();
        p.on_load(0, at(0, 0), &mut l);
        p.on_read_ahead(1, at(0, 0), &mut l);
        p.on_hit(1, at(1, 0), &mut l);
        assert_eq!(l.take(), [Note::FirstUse { frame: 1 }]);
        assert!(!p.visited[1]);
        p.on_hit(1, at(2, 1), &mut l);
        assert!(p.visited[1], "its next use counts");
    }
}
