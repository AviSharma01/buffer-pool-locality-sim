//! S3-FIFO (Yang et al., SOSP 2023, Algorithm 1): a small FIFO queue (a
//! tenth of the pool), a main FIFO queue (the rest) and a ghost queue of
//! recently evicted page ids (0.9 x the pool). Each resident page has a
//! frequency, 0 to 3, raised by each hit. A missed page enters main if its id
//! is in the ghost queue, small otherwise.
//!
//! One eviction per miss, as in the authors' libCacheSim: from main while
//! main holds more than its share (or small is empty), else from small.
//! Small's tail moves to main's head with frequency 0 if it was hit at least
//! `move_at` times (2 by default: the paper's `freq > 1`), and the next tail
//! is looked at; otherwise it is evicted and its id goes to the ghost queue.
//! Main's tail with frequency above 0 goes back to main's head one lower;
//! with 0 it is evicted (not remembered).
//!
//! Setting `move=1` moves a page after one hit; the authors' blog finds a
//! one-bit counter often better for block storage.
//!
//! Here, not in the paper: the pinned page is skipped where it stands, with
//! its frequency left as it is, and a page read ahead is not used until its
//! first hit, which adds nothing.

use super::ghost::Ghosts;
use super::list::FrameList;
use super::{Ctx, FrameState, Log, Note, Policy, S3FifoSettings, Why};
use crate::{FrameIdx, PageId};

pub struct S3Fifo {
    /// Front = head (newest), back = tail (oldest).
    small: FrameList,
    main: FrameList,
    in_main: Vec<bool>,
    freq: Vec<u8>,
    /// Read ahead and not yet used.
    unused: Vec<bool>,
    page: Vec<PageId>,
    ghosts: Ghosts,
    main_cap: usize,
    ghost_cap: usize,
    move_at: u8,
    /// The incoming page was found in the ghost queue while making room.
    to_main: Option<PageId>,
}

pub const MAX_FREQ: u8 = 3;

impl S3Fifo {
    pub fn with(frames: usize, settings: S3FifoSettings) -> Self {
        let small_cap = (frames / 10).max(1);
        Self {
            small: FrameList::new(frames),
            main: FrameList::new(frames),
            in_main: vec![false; frames],
            freq: vec![0; frames],
            unused: vec![false; frames],
            page: vec![0; frames],
            ghosts: Ghosts::default(),
            main_cap: frames.saturating_sub(small_cap),
            ghost_cap: frames * 9 / 10,
            move_at: settings.move_at,
            to_main: None,
        }
    }

    /// The tail of `queue`, or the page in front of it when the tail is pinned.
    fn tail(queue: &FrameList, pinned: Option<FrameIdx>) -> Option<FrameIdx> {
        queue.back_except(pinned)
    }

    fn evict_small(&mut self, pinned: Option<FrameIdx>, log: &mut Log) -> Option<FrameIdx> {
        while let Some(t) = Self::tail(&self.small, pinned) {
            self.small.remove(t);
            if self.freq[t] >= self.move_at {
                self.freq[t] = 0;
                self.in_main[t] = true;
                self.main.push_front(t);
                log.push(Note::ToMain { frame: t });
            } else {
                self.ghosts.push(self.page[t]);
                self.ghosts.trim(self.ghost_cap);
                log.push(Note::Evict {
                    frame: t,
                    why: Why::SmallTail { freq: self.freq[t] },
                });
                return Some(t);
            }
        }
        None
    }

    fn evict_main(&mut self, pinned: Option<FrameIdx>, log: &mut Log) -> Option<FrameIdx> {
        // Each pass lowers a frequency, so this ends within 4 x |main| steps.
        while let Some(t) = Self::tail(&self.main, pinned) {
            let freq = self.freq[t];
            if freq == 0 {
                self.main.remove(t);
                log.push(Note::Evict {
                    frame: t,
                    why: Why::MainTail,
                });
                return Some(t);
            }
            self.freq[t] = freq - 1;
            self.main.move_to_front(t);
            log.push(Note::Swept {
                frame: t,
                from: freq,
                to: freq - 1,
            });
        }
        None
    }
}

impl Policy for S3Fifo {
    fn on_hit(&mut self, frame: FrameIdx, _ctx: Ctx, log: &mut Log) {
        if std::mem::take(&mut self.unused[frame]) {
            log.push(Note::FirstUse { frame });
        } else if self.freq[frame] < MAX_FREQ {
            let from = self.freq[frame];
            self.freq[frame] = from + 1;
            log.push(Note::Counted {
                frame,
                from,
                to: from + 1,
            });
        }
    }

    fn on_load(&mut self, frame: FrameIdx, ctx: Ctx, log: &mut Log) {
        let remembered = self.to_main.take() == Some(ctx.page) || self.ghosts.remove(ctx.page);
        self.page[frame] = ctx.page;
        self.freq[frame] = 0;
        self.unused[frame] = false;
        self.in_main[frame] = remembered;
        if remembered {
            self.main.push_front(frame);
            log.push(Note::FromGhost { frame });
        } else {
            self.small.push_front(frame);
        }
    }

    fn on_read_ahead(&mut self, frame: FrameIdx, ctx: Ctx, log: &mut Log) {
        self.on_load(frame, ctx, log);
        self.unused[frame] = true;
    }

    fn victim(&mut self, ctx: Ctx, pinned: Option<FrameIdx>, log: &mut Log) -> FrameIdx {
        // The incoming page's ghost entry must not be trimmed away by its
        // own eviction, so it is taken out first (as libCacheSim does).
        if self.ghosts.remove(ctx.page) {
            self.to_main = Some(ctx.page);
        }
        let main_first = self.main.len() > self.main_cap || self.small.is_empty();
        let found = if main_first {
            self.evict_main(pinned, log)
                .or_else(|| self.evict_small(pinned, log))
        } else {
            self.evict_small(pinned, log)
                .or_else(|| self.evict_main(pinned, log))
        };
        found.expect("pool has an unpinned frame")
    }

    fn state(&self, frame: FrameIdx) -> FrameState {
        let (main, queue) = if self.in_main[frame] {
            (true, &self.main)
        } else {
            (false, &self.small)
        };
        FrameState::S3Fifo {
            main,
            freq: self.freq[frame],
            rank: queue.behind(frame),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::policy::test_util::log;

    const PAPER: S3FifoSettings = S3FifoSettings::DEFAULT;

    fn ctx(pos: usize, page: PageId) -> Ctx {
        Ctx {
            pos,
            query: pos,
            scan: None,
            page,
        }
    }

    /// Frames 0..n hold pages 100.. in load order, all in small.
    fn filled(n: usize, settings: S3FifoSettings) -> S3Fifo {
        let mut p = S3Fifo::with(n, settings);
        for f in 0..n {
            p.on_load(f, ctx(f, 100 + f as PageId), &mut log());
        }
        p
    }

    fn hit(p: &mut S3Fifo, frame: FrameIdx, times: usize) {
        for _ in 0..times {
            p.on_hit(frame, ctx(0, 0), &mut log());
        }
    }

    #[test]
    fn sizes_follow_the_paper_with_at_least_one_small_frame() {
        let p = S3Fifo::with(100, PAPER);
        assert_eq!((p.main_cap, p.ghost_cap), (90, 90));
        let p = S3Fifo::with(15, PAPER);
        assert_eq!((p.main_cap, p.ghost_cap), (14, 13), "small is 15 / 10 = 1");
        let p = S3Fifo::with(1, PAPER);
        assert_eq!((p.main_cap, p.ghost_cap), (0, 0));
    }

    #[test]
    fn two_hits_move_a_page_from_small_to_main_and_one_does_not() {
        let mut p = filled(10, PAPER);
        hit(&mut p, 0, 2);
        hit(&mut p, 1, 1);
        let mut l = log();
        let f = p.victim(ctx(10, 500), None, &mut l);
        assert_eq!(f, 1, "the tail moved to main, the next tail had one hit");
        assert_eq!(
            l.take(),
            [
                Note::ToMain { frame: 0 },
                Note::Evict {
                    frame: 1,
                    why: Why::SmallTail { freq: 1 }
                },
            ]
        );
        assert_eq!(
            p.state(0),
            FrameState::S3Fifo {
                main: true,
                freq: 0,
                rank: 0
            }
        );
        assert!(p.ghosts.contains(101));
    }

    #[test]
    fn with_move_1_one_hit_is_enough() {
        let mut p = filled(10, S3FifoSettings { move_at: 1 });
        hit(&mut p, 0, 1);
        assert_eq!(p.victim(ctx(10, 500), None, &mut log()), 1);
        assert!(p.in_main[0]);
    }

    #[test]
    fn a_page_remembered_by_the_ghost_queue_enters_main() {
        let mut p = filled(10, PAPER);
        let f = p.victim(ctx(10, 500), None, &mut log()); // evicts page 100
        p.on_load(f, ctx(10, 500), &mut log());
        assert!(!p.in_main[f], "a new page enters small");
        let f = p.victim(ctx(11, 100), None, &mut log()); // page 100 again
        let mut l = log();
        p.on_load(f, ctx(11, 100), &mut l);
        assert_eq!(l.take(), [Note::FromGhost { frame: f }]);
        assert!(
            p.in_main[f] && !p.ghosts.contains(100),
            "taken out of the ghost queue"
        );
    }

    #[test]
    fn main_gives_hit_pages_another_pass_one_lower() {
        let mut p = filled(10, S3FifoSettings { move_at: 1 });
        for f in 0..10 {
            hit(&mut p, f, 1);
        }
        // Every page moves to main at frequency 0, leaving small empty, so
        // main's tail goes at once.
        let mut l = log();
        assert_eq!(p.victim(ctx(10, 500), None, &mut l), 0);
        assert_eq!(
            l.take().last(),
            Some(&Note::Evict {
                frame: 0,
                why: Why::MainTail
            })
        );
        p.on_load(0, ctx(10, 500), &mut log()); // into small
        hit(&mut p, 1, 2); // main's tail, now at 2
        hit(&mut p, 0, 1); // enough to move on
        let mut l = log();
        assert_eq!(p.victim(ctx(11, 501), None, &mut l), 2);
        assert_eq!(
            l.take(),
            [
                Note::ToMain { frame: 0 },
                Note::Swept {
                    frame: 1,
                    from: 2,
                    to: 1
                },
                Note::Evict {
                    frame: 2,
                    why: Why::MainTail
                },
            ],
            "small emptied into main, which is now over its share"
        );
    }

    #[test]
    fn with_main_at_its_share_small_gives_the_victim() {
        let mut p = filled(10, S3FifoSettings { move_at: 1 });
        for f in 0..10 {
            hit(&mut p, f, 1);
        }
        p.victim(ctx(10, 500), None, &mut log());
        p.on_load(0, ctx(10, 500), &mut log());
        hit(&mut p, 1, 2);
        assert_eq!(
            p.victim(ctx(11, 501), None, &mut log()),
            0,
            "main holds exactly 9"
        );
    }

    #[test]
    fn the_ghost_queue_keeps_at_most_its_share() {
        let mut p = filled(10, PAPER); // ghost cap 9
        for i in 0..30 {
            let page = 1000 + i;
            let f = p.victim(ctx(10 + i as usize, page), None, &mut log());
            p.on_load(f, ctx(10 + i as usize, page), &mut log());
        }
        assert_eq!(p.ghosts.len(), 9);
    }

    #[test]
    fn the_pinned_page_is_skipped_where_it_stands() {
        let mut p = filled(10, PAPER);
        hit(&mut p, 0, 1);
        assert_eq!(p.victim(ctx(10, 500), Some(0), &mut log()), 1);
        assert_eq!(
            p.state(0),
            FrameState::S3Fifo {
                main: false,
                freq: 1,
                rank: 0
            }
        );
        let mut p = filled(1, PAPER);
        assert_eq!(
            p.victim(ctx(1, 500), None, &mut log()),
            0,
            "one frame still evicts"
        );
    }

    #[test]
    fn a_page_read_ahead_adds_nothing_on_its_first_use() {
        let mut p = S3Fifo::with(10, PAPER);
        let mut l = log();
        p.on_read_ahead(0, ctx(0, 7), &mut l);
        p.on_hit(0, ctx(1, 7), &mut l);
        assert_eq!(l.take(), [Note::FirstUse { frame: 0 }]);
        assert_eq!(p.freq[0], 0);
        hit(&mut p, 0, 5);
        assert_eq!(p.freq[0], MAX_FREQ, "later hits count, up to 3");
    }
}
