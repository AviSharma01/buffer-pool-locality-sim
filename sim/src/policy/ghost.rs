//! A queue of page ids that are no longer in the pool, oldest first, for
//! policies that remember recent evictions (S3-FIFO's ghost queue, ARC's B1
//! and B2). Membership, adding at the newest end, dropping the oldest and
//! removing any page are all constant time (amortised): a removed page leaves
//! a stale entry behind that is skipped when it reaches the front.

use std::collections::{HashMap, VecDeque};

use crate::PageId;

#[derive(Debug, Default)]
pub struct Ghosts {
    /// Oldest first; an entry is live only if `live` holds the same stamp.
    order: VecDeque<(PageId, u64)>,
    live: HashMap<PageId, u64>,
    stamp: u64,
}

impl Ghosts {
    pub fn len(&self) -> usize {
        self.live.len()
    }

    pub fn contains(&self, page: PageId) -> bool {
        self.live.contains_key(&page)
    }

    /// Add `page` at the newest end (moving it there if already present).
    pub fn push(&mut self, page: PageId) {
        self.stamp += 1;
        self.live.insert(page, self.stamp);
        self.order.push_back((page, self.stamp));
        self.compact();
    }

    /// Remove `page`; true if it was there.
    pub fn remove(&mut self, page: PageId) -> bool {
        let was = self.live.remove(&page).is_some();
        self.compact();
        was
    }

    /// Drop and return the oldest page.
    pub fn pop_oldest(&mut self) -> Option<PageId> {
        while let Some((page, stamp)) = self.order.pop_front() {
            if self.live.get(&page) == Some(&stamp) {
                self.live.remove(&page);
                return Some(page);
            }
        }
        None
    }

    /// Drop the oldest pages until at most `cap` remain.
    pub fn trim(&mut self, cap: usize) {
        while self.len() > cap {
            self.pop_oldest();
        }
    }

    /// Keep stale entries from outgrowing the live ones.
    fn compact(&mut self) {
        if self.order.len() > 2 * self.live.len() + 16 {
            let live = &self.live;
            self.order
                .retain(|(page, stamp)| live.get(page) == Some(stamp));
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn keeps_age_order_through_removals_and_re_adds() {
        let mut g = Ghosts::default();
        for p in [1, 2, 3, 4] {
            g.push(p);
        }
        assert!(g.remove(2));
        assert!(!g.remove(2), "already gone");
        g.push(1); // 1 is now the newest
        assert_eq!(g.len(), 3);
        assert_eq!(g.pop_oldest(), Some(3));
        assert_eq!(g.pop_oldest(), Some(4));
        assert_eq!(g.pop_oldest(), Some(1));
        assert_eq!(g.pop_oldest(), None);
        assert_eq!(g.len(), 0);
    }

    #[test]
    fn trims_to_a_cap_and_stays_small_under_churn() {
        let mut g = Ghosts::default();
        for p in 0..10_000 {
            g.push(p % 50);
            if p % 3 == 0 {
                g.remove((p + 7) % 50);
            }
            g.trim(20);
            assert!(g.len() <= 20);
            assert!(
                g.order.len() <= 2 * g.len() + 17,
                "stale entries are compacted"
            );
        }
        g.trim(0);
        assert!(g.len() == 0 && !g.contains(3));
    }
}
