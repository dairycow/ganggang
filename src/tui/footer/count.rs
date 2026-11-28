//! How the footer shortens a token count: whole below a thousand, then
//! thousands, millions, billions or trillions by the largest unit the
//! count fills (`1.5k`, `340k`, `12M`, `1.2B`), so a long session's
//! totals keep the row to one line.

/// The units and their size, smallest first.
const UNITS: [(&str, u64); 4] = [
    ("k", 1_000),
    ("M", 1_000_000),
    ("B", 1_000_000_000),
    ("T", 1_000_000_000_000),
];

/// A count as the footer prints it: `305` under a thousand; from there
/// the largest unit it fills, with tenths while it is under ten of that
/// unit (`1.5k`, `9.9k`, `10k`, `340k`, `1.2M`). The figure is cut, not
/// rounded, so it never reads above the count.
pub fn short(n: u64) -> String {
    for &(unit, scale) in UNITS.iter().rev() {
        if n < scale {
            continue;
        }
        let whole = n / scale;
        // `n % scale` is under a trillion, so the tenths fit a `u64`.
        let tenths = (n % scale) * 10 / scale;
        if whole < 10 && tenths > 0 {
            return format!("{whole}.{tenths}{unit}");
        }
        return format!("{whole}{unit}");
    }
    n.to_string()
}
