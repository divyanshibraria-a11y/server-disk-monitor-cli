"""Evaluate disk-capacity rules against daily CSV snapshots."""

import argparse
import csv
import json
import sys
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation


CSV_FIELDS = {"date", "host", "used_gb", "total_gb", "inode_pct"}
RULE_FIELDS = {
    "utilization_pct": ("threshold_pct", "hysteresis_pct"),
    "daily_growth_gb": ("min_delta_gb", "streak_days"),
    "days_to_full": ("max_days_left", "lookback_days"),
    "inode_divergence": ("min_gap_pct",),
}
# Highest first, so a jump across several levels produces one actionable alert.
CAPACITY_LEVELS = ((98, "EMERGENCY"), (95, "CRITICAL"), (90, "HIGH"), (85, "EARLY_WARNING"))
FORECAST_DAYS = 5


def day_from_text(value):
    day = date.fromisoformat(value)
    if day.isoformat() != value:
        raise ValueError("date must use YYYY-MM-DD")
    return day


def number(value, field, maximum=None):
    try:
        result = Decimal(str(value))
    except InvalidOperation as error:
        raise ValueError(f"{field} must be a number") from error
    if not result.is_finite() or result < 0 or (maximum is not None and result > maximum):
        allowed = f"0 to {maximum}" if maximum is not None else "0 or greater"
        raise ValueError(f"{field} must be finite and {allowed}")
    return result


def display(value):
    return format(value.normalize(), "f")


def field_text(value, field):
    if not isinstance(value, str) or not value.strip() or any(c in value for c in "\r\n\t"):
        raise ValueError(f"{field} must be nonempty text on one line")
    return value.strip()


@dataclass(frozen=True)
class Snapshot:
    day: date
    used: Decimal
    total: Decimal
    inode: Decimal

    @property
    def utilization(self):
        return self.used * 100 / self.total


@dataclass(frozen=True)
class Rule:
    id: str
    host: str
    kind: str
    threshold: Decimal
    days: int = 0
    hysteresis: Decimal = Decimal(0)

    def label(self):
        value = display(self.threshold)
        if self.kind == "daily_growth_gb":
            return f"{self.kind} >= {value}GB ({self.days}d)"
        if self.kind == "days_to_full":
            return f"{self.kind} <= {value}d ({self.days}d)"
        return f"{self.kind} >= {value}%"


def read_rules(stream):
    raw = json.load(stream, parse_float=Decimal)
    if not isinstance(raw, list):
        raise ValueError("rules JSON must contain an array")
    rules = []
    seen = set()
    for index, item in enumerate(raw, 1):
        try:
            if not isinstance(item, dict):
                raise ValueError("rule must be an object")
            rule_id = item["id"]
            if type(rule_id) is int:
                rule_id = str(rule_id)
            rule_id = field_text(rule_id, "id")
            if rule_id in seen:
                raise ValueError(f"duplicate id {rule_id!r}")
            host = field_text(item["host"], "host")
            kind = field_text(item["type"], "type")
            if kind not in RULE_FIELDS:
                raise ValueError(f"unknown type {kind!r}")
            threshold_field, *other_fields = RULE_FIELDS[kind]
            maximum = 100 if kind in {"utilization_pct", "inode_divergence"} else None
            threshold = number(item[threshold_field], threshold_field, maximum)
            days = 0
            hysteresis = Decimal(0)
            if kind == "utilization_pct":
                hysteresis = number(item["hysteresis_pct"], "hysteresis_pct", 100)
            elif other_fields:
                days = item[other_fields[0]]
                if type(days) is not int or days < 1:
                    raise ValueError(f"{other_fields[0]} must be a positive integer")
            rules.append(Rule(rule_id, host, kind, threshold, days, hysteresis))
            seen.add(rule_id)
        except KeyError as error:
            raise ValueError(f"rule {index}: missing {error.args[0]}") from error
        except ValueError as error:
            raise ValueError(f"rule {index}: {error}") from error
    return rules


def read_snapshots(stream):
    reader = csv.DictReader(stream, strict=True)
    if reader.fieldnames is None or set(reader.fieldnames) != CSV_FIELDS or len(reader.fieldnames) != 5:
        raise ValueError("CSV header must contain date,host,used_gb,total_gb,inode_pct")
    valid = {}
    first_line = {}
    hosts = set()
    observed_days = set()
    issues = []
    for row in reader:
        line = reader.line_num
        try:
            day = day_from_text((row["date"] or "").strip())
            observed_days.add(day)
            host = field_text(row["host"], "host")
        except ValueError as error:
            issues.append(f"CSV line {line}: {error}")
            continue
        hosts.add(host)
        key = (host, day)
        if key in first_line:
            issues.append(f"{day} {host}: duplicate CSV rows (lines {first_line[key]} and {line}); "
                          "all rows for this host and day excluded")
            valid.pop(key, None)
            continue
        first_line[key] = line
        try:
            if None in row or any(value is None for value in row.values()):
                raise ValueError("wrong number of CSV columns")
            used = number(row["used_gb"], "used_gb")
            total = number(row["total_gb"], "total_gb")
            inode = number(row["inode_pct"], "inode_pct", 100)
            if not 0 <= used <= total or total == 0:
                raise ValueError("total_gb must be positive and used_gb must not exceed it")
            valid[key] = Snapshot(day, used, total, inode)
        except ValueError as error:
            issues.append(f"{day} {host} (CSV line {line}): {error}")
    history = defaultdict(list)
    for (host, _), snapshot in sorted(valid.items()):
        history[host].append(snapshot)
    return history, hosts, max(observed_days, default=None), issues


@dataclass
class RuleState:
    active: bool = False
    streak: int = 0

    def decide(self, qualifies, detail, keep_active=False):
        was_active = self.active
        self.active = qualifies or keep_active
        if qualifies and not was_active:
            status = "TRIGGERED"
        elif self.active:
            status = "SUPPRESSED"
        elif was_active:
            status = "RESET"
        else:
            status = "NOT_TRIGGERED"
        return status, f"{detail}; active {was_active} -> {self.active}"


def evaluate(rule, state, history, index, consecutive):
    current = history[index]
    threshold = rule.threshold
    if rule.kind == "utilization_pct":
        utilization = current.utilization
        reset_at = threshold - rule.hysteresis
        return state.decide(
            utilization >= threshold,
            f"{display(current.used)} / {display(current.total)} GB = {utilization:.2f}%; "
            f"trigger >= {display(threshold)}%, reset < {display(reset_at)}%",
            keep_active=state.active and utilization >= reset_at,
        )

    previous = history[index - 1] if consecutive else None
    if rule.kind == "daily_growth_gb":
        if previous is None:
            was_active, old_streak = state.active, state.streak
            state.active = False
            state.streak = 0
            return "NOT_EVALUATED", (
                f"no sample on the prior calendar day; streak {old_streak} -> 0; "
                f"active {was_active} -> False"
            )
        growth = current.used - previous.used
        old_streak = state.streak
        state.streak = state.streak + 1 if growth >= threshold else 0
        return state.decide(
            state.streak >= rule.days,
            f"{display(current.used)} - {display(previous.used)} GB = {display(growth)} GB; "
            f"minimum {display(threshold)} GB, streak {old_streak} -> {state.streak}/{rule.days}",
        )

    if rule.kind == "days_to_full":
        if consecutive < rule.days:
            return "NOT_EVALUATED", (
                f"{consecutive}/{rule.days} consecutive transitions available; "
                f"active stays {state.active}"
            )
        growth = current.used - history[index - rule.days].used
        remaining = current.total - current.used
        average = growth / rule.days
        detail = f"mean growth {average:.2f} GB/day over {rule.days} transitions"
        if growth <= 0:
            return state.decide(False, f"{detail}; growth must be positive")
        estimate = remaining * rule.days / growth
        return state.decide(
            remaining * rule.days <= threshold * growth,
            f"{detail}; {display(remaining)} GB left; ETA {estimate:.2f} days "
            f"(limit {display(threshold)} days)",
        )

    gap = current.inode - current.utilization
    detail = f"{current.inode:.2f}% inodes - {current.utilization:.2f}% disk = {gap:.2f} pp; "
    detail += f"threshold {display(threshold)} pp"
    if index and previous is None:
        old_active = state.active
        state.active = gap >= threshold
        return "NOT_EVALUATED", (
            f"{detail}; prior calendar day unavailable; baseline {old_active} -> {state.active}"
        )
    detail += "; initial sample" if not index else (
        f"; previous gap {previous.inode - previous.utilization:.2f} pp"
    )
    return state.decide(gap >= threshold, detail)


def missing_days(rows, as_of):
    """Report internal gaps and missing snapshots after the last valid day."""
    for previous, current in zip(rows, rows[1:]):
        if (current.day - previous.day).days > 1:
            yield previous.day + timedelta(days=1), current.day - timedelta(days=1)
    if as_of and rows[-1].day < as_of:
        yield rows[-1].day + timedelta(days=1), as_of


def capacity_warnings(rows):
    previous = None
    previous_level = 0
    forecast_active = False
    for current in rows:
        utilization = current.utilization
        level, severity = next(
            ((limit, label) for limit, label in CAPACITY_LEVELS if utilization >= limit),
            (0, ""),
        )
        growth = Decimal(0)
        if previous and (current.day - previous.day).days == 1:
            growth = current.used - previous.used
        if growth <= 0:
            eta = None
        else:
            eta = (current.total - current.used) / growth
        forecast = level == 0 and eta is not None and eta <= FORECAST_DAYS
        if level > previous_level or (forecast and not forecast_active):
            message = f"capacity at {utilization:.2f}% ({display(current.total - current.used)} GB free)"
            if eta is not None:
                message += f"; projected full in {eta:.2f} days at the latest daily growth"
            yield current.day, severity or "EARLY_WARNING", message
        previous = current
        previous_level = level
        forecast_active = forecast


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("disk_usage", help="CSV snapshot file")
    parser.add_argument("rules", help="JSON rules file")
    parser.add_argument("--trace", action="store_true", help="explain rule decisions on stderr")
    parser.add_argument("--intelligent", action="store_true", help="show capacity and monitoring warnings")
    parser.add_argument("--as-of", metavar="YYYY-MM-DD", help="check monitoring coverage through this date")
    args = parser.parse_args(argv)
    try:
        with open(args.rules, encoding="utf-8-sig") as stream:
            rules = read_rules(stream)
        with open(args.disk_usage, encoding="utf-8-sig", newline="") as stream:
            history, observed_hosts, last_day, issues = read_snapshots(stream)
        as_of = day_from_text(args.as_of) if args.as_of else last_day
        if last_day and as_of < last_day:
            raise ValueError("--as-of must be on or after the latest input date")
    except (OSError, ValueError, csv.Error) as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2

    for issue in issues:
        print(f"DATA ERROR: {issue}", file=sys.stderr)
        if args.trace:
            print(f"TRACE NOT_EVALUATED {issue}", file=sys.stderr)

    rules_by_host = defaultdict(list)
    for rule in rules:
        rules_by_host[rule.host].append(rule)
    alerts = []
    diagnostics = []
    if args.intelligent and not (observed_hosts or rules_by_host):
        diagnostics.append((str(as_of or "no-date"), "feed", "MONITORING_GAP",
                            "no valid snapshots in feed"))
    for host in sorted(observed_hosts | rules_by_host.keys()):
        rows = history.get(host, [])
        if not rows:
            last = as_of.isoformat() if as_of else "no-date"
            if args.intelligent:
                diagnostics.append((last, host, "MONITORING_GAP", "no valid snapshots"))
            if args.trace:
                for rule in rules_by_host[host]:
                    diagnostics.append((last, host, "TRACE NOT_EVALUATED",
                                        f"rule={rule.id} {rule.kind}: no valid snapshots"))
            continue
        if args.intelligent:
            for start, end in missing_days(rows, as_of):
                span = str(start) if start == end else f"{start} to {end}"
                diagnostics.append((str(start), host, "MONITORING_GAP", f"missing valid snapshots: {span}"))
            diagnostics.extend((str(day), host, level, detail)
                               for day, level, detail in capacity_warnings(rows))
        states = [(rule, RuleState()) for rule in rules_by_host[host]]
        consecutive = 0
        for index, current in enumerate(rows):
            if index and (current.day - rows[index - 1].day).days == 1:
                consecutive += 1
            else:
                consecutive = 0
            for rule, state in states:
                status, detail = evaluate(rule, state, rows, index, consecutive)
                if status == "TRIGGERED":
                    alerts.append((current.day, rule.id, host, rule.label()))
                if args.trace:
                    diagnostics.append((str(current.day), host, f"TRACE {status}",
                                        f"rule={rule.id} {rule.kind}: {detail}"))

    for day, rule_id, host, label in sorted(alerts):
        print(day, rule_id, host, label, sep="\t")
    for day, host, status, detail in sorted(diagnostics, key=lambda item: (item[0], item[1])):
        print(f"{day} {host} [{status}] {detail}", file=sys.stderr)
    return 2 if issues else 0


if __name__ == "__main__":
    sys.exit(main())
