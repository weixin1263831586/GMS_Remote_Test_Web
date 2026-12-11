/* Dashboard trend labels (date / ISO week / month / year) to ISO date ranges.

   The label is a business calendar key, not an instant: the range is the
   half-open [start, end) pair the statistics APIs accept, and every step is
   UTC date arithmetic so a host timezone can never shift a bucket boundary.
   Both the Redmine and Gerrit dashboards render the same label grammar, so the
   conversion lives here instead of in each page bundle. */
(() => {
    'use strict';

    const DAY_MS = 86400000;
    const utcDateText = date => date.toISOString().slice(0, 10);
    const utcDate = (year, monthIndex, day) => new Date(Date.UTC(year, monthIndex, day));
    const numbers = label => String(label || '').split('-').map(value => parseInt(value, 10));

    // ISO-8601 week: the week containing January 4th is week 1, Monday first.
    function isoWeekRange(year, week) {
        const jan4 = utcDate(year, 0, 4);
        const mondayOffset = (jan4.getUTCDay() + 6) % 7;
        const week1Monday = new Date(jan4.getTime() - mondayOffset * DAY_MS);
        const start = new Date(week1Monday.getTime() + (week - 1) * 7 * DAY_MS);
        return [utcDateText(start), utcDateText(new Date(start.getTime() + 7 * DAY_MS))];
    }

    function trendLabelToDateRange(granularity, label) {
        const text = String(label || '');
        if (granularity === 'date') {
            const [year, month, day] = numbers(text);
            if (!year || !month || !day) return null;
            const start = utcDate(year, month - 1, day);
            if (isNaN(start.getTime())) return null;
            return [text, utcDateText(new Date(start.getTime() + DAY_MS))];
        }
        if (granularity === 'month') {
            const [year, month] = numbers(text);
            if (!year || !month) return null;
            if (isNaN(utcDate(year, month - 1, 1).getTime())) return null;
            return [text + '-01', utcDateText(utcDate(year, month, 1))];
        }
        if (granularity === 'year') {
            const year = parseInt(text, 10);
            if (!year) return null;
            return [year + '-01-01', (year + 1) + '-01-01'];
        }
        if (granularity === 'week') {
            const match = /^(\d{4})-W(\d{2})$/.exec(text);
            if (!match) return null;
            return isoWeekRange(parseInt(match[1], 10), parseInt(match[2], 10));
        }
        return null;
    }

    // The API range is half-open; the caption shows the last included day.
    function displayTrendRange(range) {
        const [year, month, day] = numbers(range[1]);
        const end = year && month && day ? utcDate(year, month - 1, day) : null;
        const displayEnd = end ? utcDateText(new Date(end.getTime() - DAY_MS)) : range[1];
        return range[0] + ' 至 ' + displayEnd;
    }

    window.GmsCalendar = Object.freeze({utcDateText, utcDate, trendLabelToDateRange, displayTrendRange});
})();
