/* Leaves the browser's time zone where the next request reads it; the name is moviebuff/time_zones.py's COOKIE_NAME. */
(function () {
    'use strict';

    var zone;
    try {
        zone = Intl.DateTimeFormat().resolvedOptions().timeZone;
    } catch (e) {
        return;
    }
    if (!zone || !/^[A-Za-z0-9_+\-\/]+$/.test(zone)) {
        return;
    }
    var pair = 'moviebuff_time_zone=' + zone;
    if (document.cookie.split('; ').indexOf(pair) !== -1) {
        return;
    }
    document.cookie = pair + '; path=/; max-age=31536000; samesite=lax' + (location.protocol === 'https:' ? '; secure' : '');
})();
