/**
 * What the strategy server costs, in US dollars a month.
 * shortcut: copied by hand from the DigitalOcean plan; read its billing API once there is more than one bill.
 */
export const RUNNING_COSTS = {
  provider: "DigitalOcean",
  since: "2026-11-05",
  items: [
    { name: "Droplet, 2 GB, NYC", monthly: 12 },
    { name: "Weekly backups", monthly: 2.4 },
  ],
};

export const monthlyCost = () => RUNNING_COSTS.items.reduce((sum, item) => sum + item.monthly, 0);

/** Cost accrued from the server's first day through `today` (YYYY-MM-DD), billed by the day. */
export function costToDate(today: string) {
  const days = Math.max(0, Math.round((Date.parse(today) - Date.parse(RUNNING_COSTS.since)) / 86_400_000) + 1);
  return { days, amount: (monthlyCost() * 12 * days) / 365 };
}
