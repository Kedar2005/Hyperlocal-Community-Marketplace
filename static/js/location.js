/* Explicit, user-initiated geolocation helper.
 * Privacy rules:
 * - NEVER requests browser location automatically on page load.
 * - Requests permission ONLY when the user clicks a location button.
 * - Handles permission denied, unavailable, timeout, and unsupported browsers.
 * - Rounds coordinates to 4 decimals (~11m) and never saves to user profile.
 */
(function () {
  "use strict";

  function formatGeoError(err) {
    if (!err) return "Unable to retrieve your location.";
    switch (err.code) {
      case err.PERMISSION_DENIED:
        return "Location permission was denied. You can filter manually by city or area instead.";
      case err.POSITION_UNAVAILABLE:
        return "Your location is currently unavailable. Please enter a city or area manually.";
      case err.TIMEOUT:
        return "Location request timed out. Please try again or search manually by city/area.";
      default:
        return "Could not determine your location. Please enter a city or area manually.";
    }
  }

  function showStatus(el, msg, isError) {
    if (!el) return;
    el.textContent = msg;
    el.className = "geo-status " + (isError ? "error" : "ok");
    el.style.display = "block";
  }

  function bindGeoButton(btnId, latInputId, lngInputId, statusId, options) {
    const btn = document.getElementById(btnId);
    const latInput = document.getElementById(latInputId);
    const lngInput = document.getElementById(lngInputId);
    const statusEl = document.getElementById(statusId);
    if (!btn || !latInput || !lngInput) return;

    btn.addEventListener("click", function () {
      if (!navigator.geolocation) {
        showStatus(
          statusEl,
          "Your browser does not support geolocation. Please enter a city or area manually.",
          true
        );
        return;
      }

      btn.disabled = true;
      showStatus(statusEl, "Requesting approximate location…", false);

      navigator.geolocation.getCurrentPosition(
        function (pos) {
          const lat = pos.coords.latitude.toFixed(4);
          const lng = pos.coords.longitude.toFixed(4);
          latInput.value = lat;
          lngInput.value = lng;
          showStatus(
            statusEl,
            options && options.submitFormId
              ? "Location set! Finding nearby items…"
              : "Approximate coordinates added. Exact address is never shown publicly.",
            false
          );
          if (options && options.submitFormId) {
            const form = document.getElementById(options.submitFormId);
            if (form) form.submit();
          }
          btn.disabled = false;
        },
        function (err) {
          showStatus(statusEl, formatGeoError(err), true);
          btn.disabled = false;
        },
        {
          enableHighAccuracy: false,
          timeout: 8000,
          maximumAge: 300000,
        }
      );
    });
  }

  // Browse / products page nearby search
  bindGeoButton("useMyLocationBtn", "nearLat", "nearLng", "geoStatus", {
    submitFormId: "productsFilterForm",
  });

  // Add / edit product optional approximate location pin
  bindGeoButton("pinProductLocationBtn", "latitude", "longitude", "productGeoStatus", {
    submitFormId: null,
  });

  // Clear nearby coordinates button on products page
  const clearLocBtn = document.getElementById("clearLocationBtn");
  if (clearLocBtn) {
    clearLocBtn.addEventListener("click", function () {
      const lat = document.getElementById("nearLat");
      const lng = document.getElementById("nearLng");
      const city = document.getElementById("citySelect");
      const area = document.getElementById("areaInput");
      const loc = document.getElementById("locationInput");
      if (lat) lat.value = "";
      if (lng) lng.value = "";
      if (city) city.value = "";
      if (area) area.value = "";
      if (loc) loc.value = "";
      const form = document.getElementById("productsFilterForm");
      if (form) form.submit();
    });
  }
})();
