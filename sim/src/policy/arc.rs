//! ARC (Megiddo and Modha, FAST 2003, Fig. 4; IEEE Computer 2004, Fig. 1):
//! two resident LRU lists, T1 (pages used once since they entered) and T2
//! (used again), and two ghost lists of evicted page ids, B1 and B2. A target
//! `p` for T1's size adapts: a miss on a page in B1 raises it, one in B2
//! lowers it (by at least 1, more when the other ghost list is longer).
//!
//! On a miss (cases II-IV) the request is classified, `p` adapted and the
//! ghost lists trimmed first, then REPLACE evicts T1's LRU page into B1 if
//! T1 is over the target (or at it, for a page found in B2), else T2's LRU
//! page into B2. A page found in a ghost list enters T2, any other T1; a hit
//! moves a page to T2's most recent end. `p` is a real number, compared with
//! |T1| exactly.
//!
//! Here, not in the paper: the pinned page is skipped where it stands (when
//! the list REPLACE picks has nothing else, the other list gives its LRU
//! page, into its own ghost list), and a page read ahead enters like a miss
//! but is not used until its first hit, which leaves it in place.

use super::ghost::Ghosts;
use super::list::FrameList;
use super::{ArcList, Ctx, FrameState, Log, Note, Policy, Why};
use crate::{FrameIdx, PageId};

pub struct Arc {
    /// Most recent at the front.
    t1: FrameList,
    t2: FrameList,
    in_t2: Vec<bool>,
    /// Read ahead and not yet used.
    unused: Vec<bool>,
    page: Vec<PageId>,
    b1: Ghosts,
    b2: Ghosts,
    p: f64,
    c: usize,
    /// The incoming page was found in a ghost list while making room.
    to_t2: Option<PageId>,
}

impl Arc {
    pub fn new(frames: usize) -> Self {
        Self {
            t1: FrameList::new(frames),
            t2: FrameList::new(frames),
            in_t2: vec![false; frames],
            unused: vec![false; frames],
            page: vec![0; frames],
            b1: Ghosts::default(),
            b2: Ghosts::default(),
            p: 0.0,
            c: frames,
            to_t2: None,
        }
    }

    /// The target size of T1, for the viewer.
    pub fn target(&self) -> f64 {
        self.p
    }

    /// REPLACE(x, p): evict from T1 into B1 or from T2 into B2.
    fn replace(&mut self, in_b2: bool, pinned: Option<FrameIdx>, log: &mut Log) -> FrameIdx {
        let t1 = self.t1.len() as f64;
        let from_t1 = !self.t1.is_empty() && (t1 > self.p || (in_b2 && t1 == self.p));
        let (first, other) = if from_t1 {
            (ArcList::T1, ArcList::T2)
        } else {
            (ArcList::T2, ArcList::T1)
        };
        let (list, frame) = [first, other]
            .into_iter()
            .find_map(|l| self.list(l).back_except(pinned).map(|f| (l, f)))
            .expect("pool has an unpinned frame");
        self.evict(list, frame, true, log);
        frame
    }

    fn list(&self, list: ArcList) -> &FrameList {
        match list {
            ArcList::T1 => &self.t1,
            ArcList::T2 => &self.t2,
        }
    }

    /// Take `frame` out of `list`, remembering its page in that list's ghost
    /// list if `remember`.
    fn evict(&mut self, list: ArcList, frame: FrameIdx, remember: bool, log: &mut Log) {
        match list {
            ArcList::T1 => self.t1.remove(frame),
            ArcList::T2 => self.t2.remove(frame),
        }
        if remember {
            match list {
                ArcList::T1 => self.b1.push(self.page[frame]),
                ArcList::T2 => self.b2.push(self.page[frame]),
            }
        }
        log.push(Note::Evict {
            frame,
            why: Why::ListTail {
                list,
                remembered: remember,
            },
        });
    }
}

impl Policy for Arc {
    fn on_hit(&mut self, frame: FrameIdx, _ctx: Ctx, log: &mut Log) {
        if std::mem::take(&mut self.unused[frame]) {
            log.push(Note::FirstUse { frame });
            return;
        }
        // Case I: to the most recent end of T2.
        if self.in_t2[frame] {
            self.t2.move_to_front(frame);
        } else {
            self.t1.remove(frame);
            self.t2.push_front(frame);
            self.in_t2[frame] = true;
            log.push(Note::ToFrequent { frame });
        }
    }

    fn on_load(&mut self, frame: FrameIdx, ctx: Ctx, log: &mut Log) {
        self.page[frame] = ctx.page;
        self.unused[frame] = false;
        if self.to_t2.take() == Some(ctx.page) {
            self.t2.push_front(frame);
            self.in_t2[frame] = true;
            log.push(Note::FromGhost { frame });
        } else {
            self.t1.push_front(frame);
            self.in_t2[frame] = false;
        }
    }

    fn on_read_ahead(&mut self, frame: FrameIdx, ctx: Ctx, log: &mut Log) {
        self.on_load(frame, ctx, log);
        self.unused[frame] = true;
    }

    fn victim(&mut self, ctx: Ctx, pinned: Option<FrameIdx>, log: &mut Log) -> FrameIdx {
        let x = ctx.page;
        let (b1, b2) = (self.b1.len() as f64, self.b2.len() as f64);
        if self.b1.contains(x) {
            // Case II: adapt, replace, then x goes to T2.
            self.p = (self.p + (b2 / b1).max(1.0)).min(self.c as f64);
            let f = self.replace(false, pinned, log);
            self.b1.remove(x);
            self.to_t2 = Some(x);
            return f;
        }
        if self.b2.contains(x) {
            // Case III.
            self.p = (self.p - (b1 / b2).max(1.0)).max(0.0);
            let f = self.replace(true, pinned, log);
            self.b2.remove(x);
            self.to_t2 = Some(x);
            return f;
        }
        // Case IV: a page in no list. The pool is full, so |T1| + |T2| = c.
        let l1 = self.t1.len() + self.b1.len();
        if l1 == self.c {
            if self.t1.len() < self.c {
                self.b1.pop_oldest();
                self.replace(false, pinned, log)
            } else {
                // B1 is empty and T1 fills the pool: drop T1's LRU page
                // without remembering it.
                let frame = self
                    .t1
                    .back_except(pinned)
                    .expect("pool has an unpinned frame");
                self.evict(ArcList::T1, frame, false, log);
                frame
            }
        } else {
            if l1 + self.t2.len() + self.b2.len() == 2 * self.c {
                self.b2.pop_oldest();
            }
            self.replace(false, pinned, log)
        }
    }

    fn state(&self, frame: FrameIdx) -> FrameState {
        let (list, queue) = if self.in_t2[frame] {
            (ArcList::T2, &self.t2)
        } else {
            (ArcList::T1, &self.t1)
        };
        FrameState::Arc {
            list,
            rank: queue.behind(frame),
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::policy::test_util::log;

    fn ctx(pos: usize, page: PageId) -> Ctx {
        Ctx {
            pos,
            query: pos,
            scan: None,
            page,
        }
    }

    /// Serve `page` as the simulator would: a hit if resident, else a miss
    /// that evicts when the pool is full. Returns the evicted frame, if any.
    struct Pool {
        arc: Arc,
        frames: Vec<Option<PageId>>,
    }

    impl Pool {
        fn new(c: usize) -> Self {
            Self {
                arc: Arc::new(c),
                frames: vec![None; c],
            }
        }

        fn access(&mut self, page: PageId) -> Option<PageId> {
            let at = ctx(0, page);
            if let Some(f) = self.frames.iter().position(|&p| p == Some(page)) {
                self.arc.on_hit(f, at, &mut log());
                return None;
            }
            let (f, old) = match self.frames.iter().position(Option::is_none) {
                Some(f) => (f, None),
                None => {
                    let f = self.arc.victim(at, None, &mut log());
                    (f, self.frames[f])
                }
            };
            self.frames[f] = Some(page);
            self.arc.on_load(f, at, &mut log());
            old
        }

        fn sizes(&self) -> [usize; 4] {
            let a = &self.arc;
            [a.t1.len(), a.t2.len(), a.b1.len(), a.b2.len()]
        }
    }

    #[test]
    fn a_hit_moves_a_page_to_t2() {
        let mut pool = Pool::new(4);
        for page in [1, 2, 3, 1] {
            pool.access(page);
        }
        assert_eq!(pool.sizes(), [2, 1, 0, 0]);
    }

    #[test]
    fn a_scan_through_t1_never_reaches_the_ghost_lists_or_moves_p() {
        // Case IV with T1 = c: the LRU page is dropped, not remembered.
        let mut pool = Pool::new(4);
        for page in 0..20 {
            pool.access(page);
        }
        assert_eq!(pool.sizes(), [4, 0, 0, 0]);
        assert_eq!(pool.arc.target(), 0.0);
    }

    #[test]
    fn a_miss_on_a_page_in_b1_raises_p_and_brings_it_into_t2() {
        let mut pool = Pool::new(4);
        for page in [1, 2, 1, 3, 4, 5] {
            pool.access(page); // 1 is in T2; 2 is evicted from T1 into B1
        }
        assert_eq!(pool.sizes(), [3, 1, 1, 0]);
        assert_eq!(
            pool.access(2),
            Some(3),
            "T1 (3) is over p (0): its LRU page goes"
        );
        assert_eq!(pool.arc.target(), 1.0, "raised by max(|B2| / |B1|, 1)");
        assert_eq!(pool.sizes(), [2, 2, 1, 0]);
    }

    #[test]
    fn a_miss_on_a_page_in_b2_lowers_p() {
        let mut pool = Pool::new(2);
        for page in [1, 1, 2, 2, 3] {
            pool.access(page); // 1 and 2 in T2, 3 evicts T2's LRU (1) into B2
        }
        assert_eq!(pool.sizes(), [1, 1, 0, 1]);
        pool.arc.p = 2.0;
        // p drops to 1 = |T1|, and the page is in B2, so T1's LRU page goes
        // (without that clause it would be T2's).
        assert_eq!(pool.access(1), Some(3));
        assert_eq!(pool.arc.target(), 1.0);
        assert_eq!(pool.sizes(), [0, 2, 1, 0]);
    }

    #[test]
    fn the_directory_never_holds_more_than_two_pools() {
        let mut pool = Pool::new(8);
        let mut x: u64 = 7;
        for _ in 0..20_000 {
            x = x
                .wrapping_mul(6364136223846793005)
                .wrapping_add(1442695040888963407);
            let page = ((x >> 33) % 40) as PageId;
            pool.access(page);
            let [t1, t2, b1, b2] = pool.sizes();
            assert!(t1 + t2 <= 8);
            assert!(t1 + b1 <= 8, "|L1| <= c");
            assert!(t1 + t2 + b1 + b2 <= 16, "|L1| + |L2| <= 2c");
            assert!((0.0..=8.0).contains(&pool.arc.target()));
        }
    }

    #[test]
    fn the_pinned_page_is_skipped_and_the_other_list_gives_way_if_needed() {
        let mut a = Arc::new(2);
        let mut l = log();
        a.on_load(0, ctx(0, 10), &mut l);
        a.on_load(1, ctx(1, 11), &mut l);
        a.on_hit(1, ctx(2, 11), &mut l); // T1 = [0], T2 = [1]
        // |T1| = 1 > p = 0 picks T1, but its only page is pinned.
        assert_eq!(a.victim(ctx(3, 12), Some(0), &mut l), 1);
        assert!(a.b2.contains(11), "into the other list's ghost list");
        assert!(a.t1.contains(0));
    }

    #[test]
    fn a_page_read_ahead_stays_in_t1_on_its_first_use() {
        let mut a = Arc::new(4);
        let mut l = log();
        a.on_read_ahead(0, ctx(0, 10), &mut l);
        a.on_hit(0, ctx(1, 10), &mut l);
        assert_eq!(l.take(), [Note::FirstUse { frame: 0 }]);
        assert!(!a.in_t2[0]);
        a.on_hit(0, ctx(2, 10), &mut l);
        assert!(a.in_t2[0], "its next use moves it to T2");
    }
}
