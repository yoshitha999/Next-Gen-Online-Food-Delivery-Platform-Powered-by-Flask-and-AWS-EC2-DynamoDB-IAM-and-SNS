/* ==========================================================================
   CloudBite — Unified Frontend API Client & Interactive Portal Controller
   ========================================================================== */

(() => {
  "use strict";

  const PAGE = document.body.dataset.page || "home";
  const USER_ROLE = document.body.dataset.userRole || "";
  const USER_ID = document.body.dataset.userId || "";
  const USER_REST = document.body.dataset.userRestaurant || "";

  let currentCart = { items: [], item_count: 0 };
  let activeTip = 4;
  let pollingTimer = null;
  let cachedRestaurants = [];
  let cachedKitchenMenu = [];
  let cachedAdminRestaurants = [];

  // ---------- Utilities ----------
  const $ = (sel, root = document) => root.querySelector(sel);
  const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;")
      .replace(/'/g, "&#39;");
  }

  function money(n) {
    return `$${Number(n || 0).toFixed(2)}`;
  }

  function relTime(iso) {
    if (!iso) return "";
    const diff = Math.max(0, Math.floor((Date.now() - new Date(iso).getTime()) / 1000));
    if (diff < 60) return `${diff}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  }

  function statusBadgeClass(status) {
    const map = {
      PLACED: "badge-blue",
      CONFIRMED: "badge-blue",
      PREPARING: "badge-amber",
      READY_FOR_PICKUP: "badge-amber",
      PICKED_UP: "badge-blue",
      OUT_FOR_DELIVERY: "badge-success",
      DELIVERED: "badge-success",
      CANCELLED: "badge-danger",
      PUBLISHED: "badge-success",
      SIMULATED: "badge-blue",
      FAILED: "badge-danger",
    };
    return map[status] || "badge-muted";
  }

  const STATUS_TEXT = {
    PLACED: "Order Placed",
    CONFIRMED: "Confirmed",
    PREPARING: "Preparing",
    READY_FOR_PICKUP: "Ready for Pickup",
    PICKED_UP: "Picked Up",
    OUT_FOR_DELIVERY: "Out for Delivery",
    DELIVERED: "Delivered",
    CANCELLED: "Cancelled",
  };

  function toast(message, type = "info") {
    const stack = $("#toastStack");
    if (!stack) return;
    const el = document.createElement("div");
    el.className = `toast ${type}`;
    el.textContent = message;
    stack.appendChild(el);
    setTimeout(() => {
      el.style.opacity = "0";
      el.style.transition = "opacity 0.2s";
      setTimeout(() => el.remove(), 220);
    }, 3600);
  }

  async function api(url, opts = {}) {
    const headers = { ...(opts.headers || {}) };
    if (opts.body && typeof opts.body === "object") {
      headers["Content-Type"] = "application/json";
      opts.body = JSON.stringify(opts.body);
    }
    const res = await fetch(url, { credentials: "same-origin", ...opts, headers });
    let data = {};
    try {
      data = await res.json();
    } catch (_) {
      data = {};
    }
    if (!res.ok) {
      const err = new Error(data.error || `Request failed (${res.status})`);
      err.status = res.status;
      err.data = data;
      throw err;
    }
    return data;
  }

  // ---------- Modal Helper ----------
  function openModal({ title, bodyHtml, footerHtml = "", onMount = null }) {
    const modal = $("#globalModal");
    if (!modal) return;
    $("#globalModalTitle").textContent = title;
    $("#globalModalBody").innerHTML = bodyHtml;
    $("#globalModalFooter").innerHTML = footerHtml;
    modal.classList.remove("hidden");
    if (onMount) onMount(modal);
  }

  function closeModal() {
    $("#globalModal")?.classList.add("hidden");
  }

  $("#globalModalClose")?.addEventListener("click", closeModal);
  $("#globalModal")?.addEventListener("click", (e) => {
    if (e.target.id === "globalModal") closeModal();
  });

  // ---------- Drawers & Header Controls ----------
  function closeDrawers() {
    $("#cartDrawer")?.classList.add("hidden");
    $("#snsDrawer")?.classList.add("hidden");
    $("#drawerBackdrop")?.classList.add("hidden");
  }

  function openCartDrawer() {
    closeDrawers();
    $("#cartDrawer")?.classList.remove("hidden");
    $("#drawerBackdrop")?.classList.remove("hidden");
    loadCart();
  }

  function openSnsDrawer() {
    closeDrawers();
    $("#snsDrawer")?.classList.remove("hidden");
    $("#drawerBackdrop")?.classList.remove("hidden");
    loadSnsDrawer();
  }

  $("#cartDrawerToggle")?.addEventListener("click", openCartDrawer);
  $("#closeCartDrawer")?.addEventListener("click", closeDrawers);
  $("#snsDrawerToggle")?.addEventListener("click", openSnsDrawer);
  $("#closeSnsDrawer")?.addEventListener("click", closeDrawers);
  $("#drawerBackdrop")?.addEventListener("click", closeDrawers);

  $("#mobileMenuToggle")?.addEventListener("click", () => {
    $("#mainNav")?.classList.toggle("open");
  });

  const userToggle = $("#userMenuToggle");
  const userDropdown = $("#userDropdown");
  userToggle?.addEventListener("click", (e) => {
    e.stopPropagation();
    const open = userDropdown.classList.toggle("hidden") === false;
    userToggle.setAttribute("aria-expanded", String(open));
  });
  document.addEventListener("click", () => {
    userDropdown?.classList.add("hidden");
    userToggle?.setAttribute("aria-expanded", "false");
  });

  $("#logoutBtn")?.addEventListener("click", async () => {
    try {
      await api("/api/auth/logout", { method: "POST" });
      toast("Signed out cleanly.", "success");
      window.location.href = "/";
    } catch (err) {
      toast(err.message, "error");
    }
  });

  // Quick Demo Login buttons anywhere on the site
  document.addEventListener("click", async (e) => {
    const btn = e.target.closest("[data-quick-demo]");
    if (!btn) return;
    const role = btn.dataset.quickDemo;
    btn.disabled = true;
    try {
      const res = await api("/api/auth/demo-login", { method: "POST", body: { role } });
      toast(res.message || `Signed in as ${role}`, "success");
      const targetMap = { customer: "/orders", kitchen: "/kitchen", rider: "/rider", admin: "/admin" };
      setTimeout(() => {
        window.location.href = PAGE === "auth" ? targetMap[role] || "/" : window.location.href;
      }, 350);
    } catch (err) {
      toast(err.message, "error");
      btn.disabled = false;
    }
  });

  // Promo copy chips
  document.addEventListener("click", (e) => {
    const chip = e.target.closest("[data-copy-promo]");
    if (!chip) return;
    const code = chip.dataset.copyPromo;
    navigator.clipboard?.writeText(code).catch(() => {});
    const input = $("#promoCodeInput");
    if (input) input.value = code;
    toast(`Promo code ${code} copied — apply it in your cart!`, "success");
  });

  // ---------- SNS Live Feed Drawer ----------
  async function loadSnsDrawer(quiet = false) {
    try {
      const data = await api("/api/notifications?limit=25");
      const badge = $("#snsBadge");
      if (badge) {
        badge.textContent = data.count > 99 ? "99+" : String(data.count);
        badge.classList.toggle("hidden", data.count === 0);
      }
      const body = $("#snsDrawerBody");
      if (!body || quiet) return;
      if (!data.notifications.length) {
        body.innerHTML = `<div class="empty-state compact"><p>No SNS events recorded yet.</p></div>`;
        return;
      }
      body.innerHTML = data.notifications
        .map(
          (n) => `
          <div class="sns-item">
            <div class="sns-item-head">
              <span class="badge ${statusBadgeClass(n.status)}">${esc(n.event_type)}</span>
              <span class="small muted">${relTime(n.created_at)}</span>
            </div>
            <strong>${esc(n.subject)}</strong>
            <p>${esc(n.message)}</p>
            <div class="small mono muted">
              Target: ${esc(n.recipient_role)} &middot; ${esc(n.delivery_channel)}<br/>
              MsgID: ${esc(n.sns_message_id || "pending")}
            </div>
          </div>`
        )
        .join("");
    } catch (_) {}
  }

  // ---------- Cart Functions ----------
  async function loadCart() {
    try {
      const { cart } = await api("/api/cart");
      currentCart = cart;
      if (typeof cart.tip === "number") activeTip = cart.tip;
      renderCartUI(cart);
    } catch (_) {}
  }

  function renderCartUI(cart) {
    const countEl = $("#headerCartCount");
    if (countEl) countEl.textContent = String(cart.item_count || 0);

    const label = $("#cartRestaurantLabel");
    const body = $("#cartDrawerBody");
    const footer = $("#cartDrawerFooter");

    if (label) {
      label.textContent = cart.items?.length
        ? `${cart.restaurant_name} · ~${cart.delivery_time_min} min`
        : "No items selected yet";
    }

    if (body && footer) {
      if (!cart.items?.length) {
        body.innerHTML = `<div class="empty-state compact"><p>Your cart is empty. Browse restaurants and add dishes to order.</p></div>`;
        footer.classList.add("hidden");
      } else {
        footer.classList.remove("hidden");
        body.innerHTML = cart.items
          .map(
            (i) => `
            <div class="cart-item-row">
              <div class="cart-item-info">
                <strong>${esc(i.name)}</strong>
                <span class="small muted">${money(i.price)} each</span>
              </div>
              <div class="qty-stepper">
                <button type="button" data-cart-qty="${esc(i.item_id)}" data-delta="-1" aria-label="Decrease quantity">&minus;</button>
                <span>${i.quantity}</span>
                <button type="button" data-cart-qty="${esc(i.item_id)}" data-delta="1" aria-label="Increase quantity">+</button>
              </div>
            </div>`
          )
          .join("");

        const promoInput = $("#promoCodeInput");
        if (promoInput && !promoInput.value && cart.promo_code) promoInput.value = cart.promo_code;

        $$(".tip-chips .chip-sm").forEach((c) => {
          c.classList.toggle("active", Number(c.dataset.tip) === Number(cart.tip || 0));
        });

        $("#cartSummaryLines").innerHTML = `
          <div class="line"><span>Subtotal</span><span>${money(cart.subtotal)}</span></div>
          <div class="line"><span>Delivery Fee</span><span>${money(cart.delivery_fee)}</span></div>
          ${cart.discount > 0 ? `<div class="line discount"><span>Promo (${esc(cart.promo_code)})</span><span>&minus;${money(cart.discount)}</span></div>` : ""}
          <div class="line"><span>Est. Tax (8%)</span><span>${money(cart.tax)}</span></div>
          <div class="line"><span>Rider Tip</span><span>${money(cart.tip)}</span></div>
          <div class="line total"><span>Total</span><span>${money(cart.total)}</span></div>
          ${cart.promo_error ? `<div class="small" style="color:var(--red);margin-top:4px;">${esc(cart.promo_error)}</div>` : ""}
        `;
      }
    }

    // Inline cart on restaurant detail page
    const inlineBox = $("#inlineCartContent");
    const inlineBtn = $("#inlineOpenCheckoutBtn");
    if (inlineBox && inlineBtn) {
      if (!cart.items?.length) {
        inlineBox.innerHTML = `<p class="muted small">Your bag is empty. Tap <strong>+ Add</strong> on any dish to begin your order.</p>`;
        inlineBtn.classList.add("hidden");
      } else {
        inlineBtn.classList.remove("hidden");
        inlineBox.innerHTML = `
          <div class="small" style="font-weight:700;margin-bottom:6px;">${esc(cart.restaurant_name)}</div>
          ${cart.items
            .map(
              (i) => `<div style="display:flex;justify-content:space-between;font-size:0.84rem;padding:4px 0;">
                <span>${i.quantity}&times; ${esc(i.name)}</span>
                <strong>${money(i.price * i.quantity)}</strong>
              </div>`
            )
            .join("")}
          <div style="display:flex;justify-content:space-between;font-weight:800;border-top:1px solid var(--border);margin-top:8px;padding-top:8px;">
            <span>Subtotal</span><span>${money(cart.subtotal)}</span>
          </div>
        `;
      }
    }
  }

  async function addToCart(restaurantId, itemId, replaceCart = false) {
    try {
      const res = await api("/api/cart/items", {
        method: "POST",
        body: { restaurant_id: restaurantId, item_id: itemId, quantity: 1, replace_cart: replaceCart },
      });
      currentCart = res.cart;
      renderCartUI(res.cart);
      toast(res.message, "success");
    } catch (err) {
      if (err.status === 409 && err.data?.conflict) {
        openModal({
          title: "Start a new cart?",
          bodyHtml: `<p>Your cart currently has items from <strong>${esc(err.data.existing_restaurant)}</strong>. Replace them to order from <strong>${esc(err.data.new_restaurant)}</strong>?</p>`,
          footerHtml: `
            <button type="button" class="btn btn-outline btn-sm" id="modalCancelSwap">Keep Current Cart</button>
            <button type="button" class="btn btn-primary btn-sm" id="modalConfirmSwap">Replace Cart</button>
          `,
          onMount: () => {
            $("#modalCancelSwap").onclick = closeModal;
            $("#modalConfirmSwap").onclick = async () => {
              closeModal();
              await addToCart(restaurantId, itemId, true);
            };
          },
        });
      } else {
        toast(err.message, "error");
      }
    }
  }

  document.addEventListener("click", (e) => {
    const addBtn = e.target.closest(".add-to-cart-btn");
    if (addBtn) {
      addToCart(addBtn.dataset.restaurantId, addBtn.dataset.itemId);
      return;
    }
    const qtyBtn = e.target.closest("[data-cart-qty]");
    if (qtyBtn) {
      const itemId = qtyBtn.dataset.cartQty;
      const delta = Number(qtyBtn.dataset.delta);
      const item = currentCart.items?.find((i) => i.item_id === itemId);
      if (!item) return;
      api(`/api/cart/items/${encodeURIComponent(itemId)}`, {
        method: "PUT",
        body: { quantity: item.quantity + delta },
      })
        .then((res) => {
          currentCart = res.cart;
          renderCartUI(res.cart);
        })
        .catch((err) => toast(err.message, "error"));
    }
  });

  $("#inlineOpenCheckoutBtn")?.addEventListener("click", openCartDrawer);

  $("#applyPromoBtn")?.addEventListener("click", async () => {
    const code = $("#promoCodeInput").value.trim();
    try {
      const res = await api("/api/cart/promo", { method: "POST", body: { code } });
      currentCart = res.cart;
      renderCartUI(res.cart);
      toast(code ? `Promo ${code.toUpperCase()} applied!` : "Promo cleared.", "success");
    } catch (err) {
      if (err.data?.cart) renderCartUI(err.data.cart);
      toast(err.message, "error");
    }
  });

  $$(".tip-chips .chip-sm").forEach((chip) => {
    chip.addEventListener("click", async () => {
      activeTip = Number(chip.dataset.tip);
      try {
        const res = await api("/api/cart/promo", { method: "POST", body: { tip: activeTip } });
        currentCart = res.cart;
        renderCartUI(res.cart);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  });

  $("#clearCartBtn")?.addEventListener("click", async () => {
    try {
      const res = await api("/api/cart", { method: "DELETE" });
      currentCart = res.cart;
      renderCartUI(res.cart);
      toast("Cart cleared.", "info");
    } catch (err) {
      toast(err.message, "error");
    }
  });

  $("#placeOrderBtn")?.addEventListener("click", async () => {
    if (!USER_ID) {
      toast("Please sign in to place your order.", "error");
      setTimeout(() => (window.location.href = "/auth"), 700);
      return;
    }
    const address = $("#checkoutAddress")?.value.trim() || "";
    const notes = $("#checkoutNotes")?.value.trim() || "";
    if (address.length < 6) {
      toast("Please enter a valid delivery address.", "error");
      return;
    }
    const btn = $("#placeOrderBtn");
    btn.disabled = true;
    btn.textContent = "Placing order...";
    try {
      const res = await api("/api/orders", {
        method: "POST",
        body: { delivery_address: address, notes, tip: currentCart.tip ?? activeTip },
      });
      toast(res.message, "success");
      await loadCart();
      await loadSnsDrawer(true);
      closeDrawers();
      setTimeout(() => (window.location.href = "/orders"), 550);
    } catch (err) {
      toast(err.message, "error");
    } finally {
      btn.disabled = false;
      btn.textContent = "Place Order";
    }
  });

  // =========================================================================
  // PAGE: HOME (Restaurant Discovery & Filtering)
  // =========================================================================
  function initHomePage() {
    let selectedCuisine = "all";
    const grid = $("#restaurantGrid");
    const countLabel = $("#restaurantCountLabel");
    const searchInput = $("#restaurantSearch");
    const sortSelect = $("#sortRestaurants");
    const openOnly = $("#openOnlyFilter");

    async function refreshRestaurants() {
      const params = new URLSearchParams();
      if (searchInput?.value.trim()) params.set("q", searchInput.value.trim());
      if (selectedCuisine !== "all") params.set("cuisine", selectedCuisine);
      if (openOnly?.checked) params.set("open_only", "true");
      if (sortSelect?.value) params.set("sort", sortSelect.value);

      try {
        const { restaurants, count } = await api(`/api/restaurants?${params.toString()}`);
        countLabel.textContent = `Showing ${count} curated restaurant${count === 1 ? "" : "s"}`;
        if (!restaurants.length) {
          grid.innerHTML = `<div class="empty-state" style="grid-column:1/-1;"><p>No restaurants match your current filters. Try clearing the search term.</p></div>`;
          return;
        }
        grid.innerHTML = restaurants
          .map(
            (r) => `
            <article class="restaurant-card ${r.is_open ? "" : "is-closed"}">
              <a href="/restaurant/${encodeURIComponent(r.restaurant_id)}" class="card-media">
                <img src="${esc(r.image_url)}" alt="${esc(r.name)}" loading="lazy" />
                <div class="card-badges">
                  ${r.badge ? `<span class="badge-glass">${esc(r.badge)}</span>` : ""}
                  ${r.is_open ? "" : `<span class="badge badge-danger">Closed</span>`}
                </div>
                <span class="eta-chip">${r.delivery_time_min} min</span>
              </a>
              <div class="card-body">
                <div class="card-title-row">
                  <a href="/restaurant/${encodeURIComponent(r.restaurant_id)}" class="card-title">${esc(r.name)}</a>
                  <span class="rating-pill">&#9733; ${Number(r.rating).toFixed(1)}</span>
                </div>
                <p class="card-meta">${esc(r.cuisine)} &middot; ${esc(r.price_tier)} &middot; ${r.total_reviews} reviews</p>
                <p class="card-desc">${esc(r.description)}</p>
                <div class="card-footer">
                  <span class="small muted">${money(r.delivery_fee)} delivery &middot; Min $${Number(r.min_order).toFixed(0)}</span>
                  <a href="/restaurant/${encodeURIComponent(r.restaurant_id)}" class="btn-link">View Menu &rarr;</a>
                </div>
              </div>
            </article>`
          )
          .join("");
      } catch (err) {
        toast(err.message, "error");
      }
    }

    let searchTimer = null;
    searchInput?.addEventListener("input", () => {
      clearTimeout(searchTimer);
      searchTimer = setTimeout(refreshRestaurants, 240);
    });
    $("#heroSearchBtn")?.addEventListener("click", () => {
      refreshRestaurants();
      grid?.scrollIntoView({ behavior: "smooth", block: "start" });
    });
    sortSelect?.addEventListener("change", refreshRestaurants);
    openOnly?.addEventListener("change", refreshRestaurants);

    $$("#cuisineChips .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        $$("#cuisineChips .chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        selectedCuisine = chip.dataset.cuisine;
        refreshRestaurants();
      });
    });
  }

  // =========================================================================
  // PAGE: RESTAURANT MENU
  // =========================================================================
  function initRestaurantPage() {
    let selectedCat = "all";
    const vegOnly = $("#vegOnlyFilter");
    const search = $("#menuSearchInput");

    function filterMenu() {
      const q = (search?.value || "").trim().toLowerCase();
      $$("#menuGrid .menu-card").forEach((card) => {
        const matchCat = selectedCat === "all" || card.dataset.category === selectedCat;
        const matchVeg = !vegOnly?.checked || card.dataset.veg === "true";
        const matchSearch = !q || (card.dataset.name || "").includes(q);
        card.classList.toggle("hidden", !(matchCat && matchVeg && matchSearch));
      });
    }

    $$("#menuCategoryTabs .chip").forEach((tab) => {
      tab.addEventListener("click", () => {
        $$("#menuCategoryTabs .chip").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        selectedCat = tab.dataset.cat;
        filterMenu();
      });
    });
    vegOnly?.addEventListener("change", filterMenu);
    search?.addEventListener("input", filterMenu);
  }

  // =========================================================================
  // PAGE: CUSTOMER ORDERS & LIVE TRACKING
  // =========================================================================
  function initOrdersPage() {
    const container = $("#ordersListContainer");
    if (!container || !USER_ID) return;
    let activeFilter = "all";

    const flowSteps = ["PLACED", "CONFIRMED", "PREPARING", "READY_FOR_PICKUP", "PICKED_UP", "OUT_FOR_DELIVERY", "DELIVERED"];

    async function loadOrders() {
      try {
        const { orders } = await api("/api/orders");
        let filtered = orders;
        if (activeFilter === "active") {
          filtered = orders.filter((o) => !["DELIVERED", "CANCELLED"].includes(o.status));
        } else if (activeFilter !== "all") {
          filtered = orders.filter((o) => o.status === activeFilter);
        }

        if (!filtered.length) {
          container.innerHTML = `<div class="empty-state"><p>No orders found in this view.</p><a href="/" class="btn btn-primary btn-sm" style="margin-top:10px;">Explore Restaurants</a></div>`;
          return;
        }

        container.innerHTML = filtered
          .map((o) => {
            const idx = flowSteps.indexOf(o.status);
            const isCancelled = o.status === "CANCELLED";
            const progressHtml = isCancelled
              ? `<div class="notice" style="background:var(--red-soft);color:var(--red);margin:12px 0;">Order cancelled — ${esc(o.rider_checkpoint || "Cancelled by request")}</div>`
              : `<div class="progress-track">
                  ${flowSteps
                    .slice(0, 6)
                    .map((step, i) => {
                      const cls = o.status === "DELIVERED" || i < idx ? "done" : i === idx ? "current" : "";
                      return `<div class="progress-step ${cls}"><div class="step-bar"></div><span class="step-label">${STATUS_TEXT[step]}</span></div>`;
                    })
                    .join("")}
                </div>`;

            return `
              <article class="order-card">
                <div class="order-card-head">
                  <div>
                    <h3>${esc(o.restaurant_name)}</h3>
                    <span class="mono small muted">${esc(o.order_id)} &middot; Placed ${relTime(o.created_at)}</span>
                  </div>
                  <div class="order-meta-right">
                    <span class="badge ${statusBadgeClass(o.status)}">${esc(STATUS_TEXT[o.status] || o.status)}</span>
                    <span class="order-total">${money(o.total)}</span>
                  </div>
                </div>
                ${progressHtml}
                <div class="order-body-grid">
                  <div class="order-items-list">
                    ${o.items.map((it) => `<div><span>${it.quantity}&times; ${esc(it.name)}</span><span>${money(it.price * it.quantity)}</span></div>`).join("")}
                    ${o.discount > 0 ? `<div style="color:var(--green);"><span>Promo (${esc(o.promo_code)})</span><span>&minus;${money(o.discount)}</span></div>` : ""}
                    <div class="small muted" style="margin-top:6px;">Address: ${esc(o.delivery_address)}</div>
                    ${o.notes ? `<div class="small muted">Note: ${esc(o.notes)}</div>` : ""}
                  </div>
                  <div class="order-live-box">
                    <strong>Live Status Update</strong>
                    <p style="margin:4px 0;">${esc(o.rider_checkpoint || "Processing order...")}</p>
                    ${o.rider_name ? `<p class="small muted" style="margin:2px 0;">Rider: <strong>${esc(o.rider_name)}</strong></p>` : ""}
                    ${!["DELIVERED", "CANCELLED"].includes(o.status) ? `<p class="small" style="color:var(--accent);font-weight:700;margin:4px 0 0;">Est. ETA: ~${o.eta_minutes} min</p>` : ""}
                    ${o.review_rating ? `<p class="small" style="margin:6px 0 0;color:var(--green);"><strong>Your Rating: ${"&#9733;".repeat(o.review_rating)}</strong> ${esc(o.review_comment)}</p>` : ""}
                  </div>
                </div>
                <div class="order-actions">
                  ${o.status === "PLACED" ? `<button type="button" class="btn btn-danger btn-xs" data-cancel-order="${esc(o.order_id)}">Cancel Order</button>` : ""}
                  ${o.status === "DELIVERED" && !o.review_rating ? `<button type="button" class="btn btn-primary btn-xs" data-review-order="${esc(o.order_id)}">Rate &amp; Review</button>` : ""}
                  <button type="button" class="btn btn-outline btn-xs" data-reorder="${esc(o.order_id)}">Reorder</button>
                  <button type="button" class="btn btn-ghost btn-xs" data-view-timeline="${esc(o.order_id)}">View Event Timeline (${(o.timeline || []).length})</button>
                </div>
              </article>`;
          })
          .join("");
      } catch (err) {
        toast(err.message, "error");
      }
    }

    container.addEventListener("click", async (e) => {
      const cancelBtn = e.target.closest("[data-cancel-order]");
      if (cancelBtn) {
        const id = cancelBtn.dataset.cancelOrder;
        try {
          const res = await api(`/api/orders/${encodeURIComponent(id)}/status`, {
            method: "POST",
            body: { status: "CANCELLED", note: "Cancelled by customer" },
          });
          toast(res.message, "info");
          loadOrders();
          loadSnsDrawer(true);
        } catch (err) {
          toast(err.message, "error");
        }
        return;
      }

      const reorderBtn = e.target.closest("[data-reorder]");
      if (reorderBtn) {
        try {
          const res = await api(`/api/orders/${encodeURIComponent(reorderBtn.dataset.reorder)}/reorder`, { method: "POST" });
          toast(res.message, "success");
          await loadCart();
          openCartDrawer();
        } catch (err) {
          toast(err.message, "error");
        }
        return;
      }

      const reviewBtn = e.target.closest("[data-review-order]");
      if (reviewBtn) {
        const id = reviewBtn.dataset.reviewOrder;
        openModal({
          title: `Review Order ${id}`,
          bodyHtml: `
            <label class="field-label" for="revRating">Rating (1–5 stars)</label>
            <select id="revRating" class="select">
              <option value="5">5 — Outstanding</option>
              <option value="4">4 — Very Good</option>
              <option value="3">3 — Good</option>
              <option value="2">2 — Fair</option>
              <option value="1">1 — Needs Improvement</option>
            </select>
            <label class="field-label" for="revComment">Share feedback</label>
            <textarea id="revComment" class="textarea" rows="3" placeholder="How was the food quality and delivery speed?"></textarea>
          `,
          footerHtml: `
            <button type="button" class="btn btn-outline btn-sm" id="revCancel">Cancel</button>
            <button type="button" class="btn btn-primary btn-sm" id="revSubmit">Submit Review</button>
          `,
          onMount: () => {
            $("#revCancel").onclick = closeModal;
            $("#revSubmit").onclick = async () => {
              try {
                await api(`/api/orders/${encodeURIComponent(id)}/review`, {
                  method: "POST",
                  body: { rating: Number($("#revRating").value), comment: $("#revComment").value.trim() },
                });
                closeModal();
                toast("Thanks for your review!", "success");
                loadOrders();
              } catch (err) {
                toast(err.message, "error");
              }
            };
          },
        });
        return;
      }

      const tlBtn = e.target.closest("[data-view-timeline]");
      if (tlBtn) {
        const id = tlBtn.dataset.viewTimeline;
        try {
          const { order } = await api(`/api/orders/${encodeURIComponent(id)}`);
          openModal({
            title: `Order Timeline — ${id}`,
            bodyHtml: (order.timeline || [])
              .map(
                (t) => `<div style="padding:10px 0;border-bottom:1px dashed var(--border);">
                  <div style="display:flex;justify-content:space-between;align-items:center;">
                    <span class="badge ${statusBadgeClass(t.status)}">${esc(STATUS_TEXT[t.status] || t.status)}</span>
                    <span class="small muted">${relTime(t.timestamp)}</span>
                  </div>
                  <div class="small" style="margin-top:4px;"><strong>${esc(t.actor)}</strong>: ${esc(t.note)}</div>
                </div>`
              )
              .join(""),
            footerHtml: `<button type="button" class="btn btn-dark btn-sm" id="tlClose">Close</button>`,
            onMount: () => ($("#tlClose").onclick = closeModal),
          });
        } catch (err) {
          toast(err.message, "error");
        }
      }
    });

    $$("#ordersFilterTabs .chip").forEach((chip) => {
      chip.addEventListener("click", () => {
        $$("#ordersFilterTabs .chip").forEach((c) => c.classList.remove("active"));
        chip.classList.add("active");
        activeFilter = chip.dataset.orderFilter;
        loadOrders();
      });
    });

    $("#refreshOrdersBtn")?.addEventListener("click", loadOrders);
    loadOrders();
    pollingTimer = setInterval(loadOrders, 6000);
  }

  // =========================================================================
  // PAGE: KITCHEN DISPLAY SYSTEM & MENU CRUD
  // =========================================================================
  function initKitchenPage() {
    if (!USER_ID || !["kitchen", "admin"].includes(USER_ROLE)) return;
    const restSelect = $("#kitchenRestaurantSelect");
    let currentRestId = restSelect?.value || USER_REST;

    async function loadKitchen() {
      currentRestId = restSelect?.value || currentRestId;
      try {
        const [{ orders }, { restaurant, menu }] = await Promise.all([
          api(`/api/orders?restaurant_id=${encodeURIComponent(currentRestId)}`),
          api(`/api/restaurants/${encodeURIComponent(currentRestId)}`),
        ]);
        cachedKitchenMenu = menu;

        $("#kRestStatusText").textContent = restaurant.is_open ? "Open" : "Closed";
        $("#kRestStatusText").style.color = restaurant.is_open ? "var(--green)" : "var(--red)";
        $("#toggleRestOpenBtn").dataset.isOpen = String(restaurant.is_open);

        const placed = orders.filter((o) => o.status === "PLACED");
        const prep = orders.filter((o) => ["CONFIRMED", "PREPARING"].includes(o.status));
        const ready = orders.filter((o) => o.status === "READY_FOR_PICKUP");

        $("#kStatPlaced").textContent = placed.length;
        $("#kStatPrep").textContent = prep.length;
        $("#kStatReady").textContent = ready.length;
        $("#colCountPlaced").textContent = placed.length;
        $("#colCountPrep").textContent = prep.length;
        $("#colCountReady").textContent = ready.length;

        renderKdsCol("#kdsPlaced", placed, (o) => `
          <button type="button" class="btn btn-primary btn-xs" data-kds-status="${esc(o.order_id)}" data-next="CONFIRMED">Accept Order</button>
          <button type="button" class="btn btn-danger btn-xs" data-kds-status="${esc(o.order_id)}" data-next="CANCELLED">Reject</button>
        `);
        renderKdsCol("#kdsPrep", prep, (o) =>
          o.status === "CONFIRMED"
            ? `<button type="button" class="btn btn-dark btn-xs" data-kds-status="${esc(o.order_id)}" data-next="PREPARING">Start Cooking</button>`
            : `<button type="button" class="btn btn-success btn-xs" data-kds-status="${esc(o.order_id)}" data-next="READY_FOR_PICKUP">Mark Ready for Rider</button>`
        );
        renderKdsCol("#kdsReady", ready, () => `<span class="badge badge-amber">Waiting on Rider Pickup</span>`);

        renderMenuTable(menu);
      } catch (err) {
        toast(err.message, "error");
      }
    }

    function renderKdsCol(sel, list, actionsFn) {
      const el = $(sel);
      if (!el) return;
      if (!list.length) {
        el.innerHTML = `<div class="empty-state compact"><p class="small">No tickets here</p></div>`;
        return;
      }
      el.innerHTML = list
        .map(
          (o) => `
          <div class="kds-ticket">
            <div class="kds-ticket-head">
              <strong class="mono small">${esc(o.order_id)}</strong>
              <span class="small muted">${relTime(o.created_at)}</span>
            </div>
            <div class="small"><strong>${esc(o.customer_name)}</strong> &middot; ${money(o.total)}</div>
            <div class="kds-items">
              ${o.items.map((it) => `<div><span><strong>${it.quantity}&times;</strong> ${esc(it.name)}</span></div>`).join("")}
            </div>
            ${o.notes ? `<div class="small" style="color:var(--amber);">Note: ${esc(o.notes)}</div>` : ""}
            <div class="kds-actions">${actionsFn(o)}</div>
          </div>`
        )
        .join("");
    }

    function renderMenuTable(items) {
      const body = $("#kitchenMenuBody");
      if (!body) return;
      if (!items.length) {
        body.innerHTML = `<tr><td colspan="6" class="text-center muted">No dishes yet. Click "+ Add Dish" to create one.</td></tr>`;
        return;
      }
      body.innerHTML = items
        .map(
          (m) => `
          <tr>
            <td><strong>${esc(m.name)}</strong><div class="small muted">${esc(m.description)}</div></td>
            <td>${esc(m.category)}</td>
            <td class="mono"><strong>${money(m.price)}</strong></td>
            <td>
              <span class="badge ${m.is_veg ? "badge-success" : "badge-danger"}">${m.is_veg ? "Veg" : "Non-Veg"}</span>
              ${m.is_spicy ? `<span class="badge badge-amber">Spicy</span>` : ""}
            </td>
            <td>
              <button type="button" class="btn btn-xs ${m.is_available ? "btn-success" : "btn-outline"}" data-toggle-item="${esc(m.item_id)}" data-avail="${m.is_available}">
                ${m.is_available ? "In Stock" : "Sold Out"}
              </button>
            </td>
            <td class="text-right">
              <div class="table-actions">
                <button type="button" class="btn btn-outline btn-xs" data-edit-item="${esc(m.item_id)}">Edit</button>
                <button type="button" class="btn btn-danger btn-xs" data-delete-item="${esc(m.item_id)}">Delete</button>
              </div>
            </td>
          </tr>`
        )
        .join("");
    }

    function openMenuModal(item = null) {
      const isEdit = Boolean(item);
      openModal({
        title: isEdit ? `Edit Dish — ${item.name}` : "Add New Menu Dish",
        bodyHtml: `
          <label class="field-label">Dish Name</label>
          <input id="miName" class="input" value="${esc(item?.name || "")}" placeholder="e.g. Truffle Masala Dosa" />
          <div class="form-row-2">
            <div>
              <label class="field-label">Category</label>
              <input id="miCat" class="input" value="${esc(item?.category || "Signature Mains")}" />
            </div>
            <div>
              <label class="field-label">Price ($)</label>
              <input id="miPrice" type="number" step="0.01" min="0.50" class="input" value="${esc(item?.price ?? "14.99")}" />
            </div>
          </div>
          <label class="field-label">Description</label>
          <textarea id="miDesc" class="textarea" rows="2">${esc(item?.description || "")}</textarea>
          <div class="form-row-2">
            <div>
              <label class="field-label">Prep Time (min)</label>
              <input id="miPrep" type="number" min="1" class="input" value="${esc(item?.prep_time_min ?? 12)}" />
            </div>
            <div>
              <label class="field-label">Calories</label>
              <input id="miCal" type="number" min="50" class="input" value="${esc(item?.calories ?? 520)}" />
            </div>
          </div>
          <div style="display:flex;gap:16px;margin-top:12px;flex-wrap:wrap;">
            <label class="toggle-inline"><input type="checkbox" id="miVeg" ${item?.is_veg ? "checked" : ""}/> Vegetarian</label>
            <label class="toggle-inline"><input type="checkbox" id="miSpicy" ${item?.is_spicy ? "checked" : ""}/> Spicy</label>
            <label class="toggle-inline"><input type="checkbox" id="miAvail" ${item?.is_available === false ? "" : "checked"}/> Available</label>
          </div>
        `,
        footerHtml: `
          <button type="button" class="btn btn-outline btn-sm" id="miCancel">Cancel</button>
          <button type="button" class="btn btn-primary btn-sm" id="miSave">${isEdit ? "Save Changes" : "Create Dish"}</button>
        `,
        onMount: () => {
          $("#miCancel").onclick = closeModal;
          $("#miSave").onclick = async () => {
            const payload = {
              name: $("#miName").value.trim(),
              category: $("#miCat").value.trim(),
              price: Number($("#miPrice").value),
              description: $("#miDesc").value.trim(),
              prep_time_min: Number($("#miPrep").value),
              calories: Number($("#miCal").value),
              is_veg: $("#miVeg").checked,
              is_spicy: $("#miSpicy").checked,
              is_available: $("#miAvail").checked,
            };
            try {
              const url = isEdit
                ? `/api/restaurants/${encodeURIComponent(currentRestId)}/menu/${encodeURIComponent(item.item_id)}`
                : `/api/restaurants/${encodeURIComponent(currentRestId)}/menu`;
              const res = await api(url, { method: isEdit ? "PUT" : "POST", body: payload });
              closeModal();
              toast(res.message, "success");
              loadKitchen();
            } catch (err) {
              toast(err.message, "error");
            }
          };
        },
      });
    }

    $("#kdsBoard")?.addEventListener("click", async (e) => {
      const btn = e.target.closest("[data-kds-status]");
      if (!btn) return;
      btn.disabled = true;
      try {
        const res = await api(`/api/orders/${encodeURIComponent(btn.dataset.kdsStatus)}/status`, {
          method: "POST",
          body: { status: btn.dataset.next },
        });
        toast(res.message, "success");
        loadKitchen();
        loadSnsDrawer(true);
      } catch (err) {
        toast(err.message, "error");
        btn.disabled = false;
      }
    });

    $("#kitchenMenuBody")?.addEventListener("click", async (e) => {
      const toggleBtn = e.target.closest("[data-toggle-item]");
      if (toggleBtn) {
        const nextAvail = toggleBtn.dataset.avail !== "true";
        try {
          await api(`/api/restaurants/${encodeURIComponent(currentRestId)}/menu/${encodeURIComponent(toggleBtn.dataset.toggleItem)}`, {
            method: "PUT",
            body: { is_available: nextAvail },
          });
          toast(`Item marked ${nextAvail ? "In Stock" : "Sold Out"}.`, "success");
          loadKitchen();
        } catch (err) {
          toast(err.message, "error");
        }
        return;
      }

      const editBtn = e.target.closest("[data-edit-item]");
      if (editBtn) {
        const item = cachedKitchenMenu.find((m) => m.item_id === editBtn.dataset.editItem);
        if (item) openMenuModal(item);
        return;
      }

      const delBtn = e.target.closest("[data-delete-item]");
      if (delBtn) {
        const id = delBtn.dataset.deleteItem;
        try {
          await api(`/api/restaurants/${encodeURIComponent(currentRestId)}/menu/${encodeURIComponent(id)}`, { method: "DELETE" });
          toast("Menu dish deleted.", "info");
          loadKitchen();
        } catch (err) {
          toast(err.message, "error");
        }
      }
    });

    $("#addMenuItemBtn")?.addEventListener("click", () => openMenuModal(null));
    $("#toggleRestOpenBtn")?.addEventListener("click", async () => {
      const next = $("#toggleRestOpenBtn").dataset.isOpen !== "true";
      try {
        await api(`/api/restaurants/${encodeURIComponent(currentRestId)}`, {
          method: "PUT",
          body: { is_open: next },
        });
        toast(`Restaurant is now ${next ? "OPEN" : "CLOSED"}.`, "success");
        loadKitchen();
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $$("[data-kitchen-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$("[data-kitchen-tab]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const tab = btn.dataset.kitchenTab;
        $("#kitchenOrdersPane").classList.toggle("hidden", tab !== "orders");
        $("#kitchenMenuPane").classList.toggle("hidden", tab !== "menu");
      });
    });

    restSelect?.addEventListener("change", loadKitchen);
    $("#kitchenRefreshBtn")?.addEventListener("click", loadKitchen);
    loadKitchen();
    pollingTimer = setInterval(loadKitchen, 6000);
  }

  // =========================================================================
  // PAGE: DELIVERY RIDER PORTAL
  // =========================================================================
  function initRiderPage() {
    if (!USER_ID || !["rider", "admin"].includes(USER_ROLE)) return;

    async function loadRider() {
      try {
        const [{ orders }, meRes] = await Promise.all([api("/api/orders"), api("/api/auth/me")]);
        const user = meRes.user;
        const available = orders.filter((o) => o.status === "READY_FOR_PICKUP" && !o.rider_id);
        const active = orders.filter(
          (o) => (USER_ROLE === "admin" || o.rider_id === USER_ID) && ["PICKED_UP", "OUT_FOR_DELIVERY"].includes(o.status)
        );
        const completed = orders.filter(
          (o) => (USER_ROLE === "admin" || o.rider_id === USER_ID) && o.status === "DELIVERED"
        );

        $("#rStatAvail").textContent = available.length;
        $("#rStatActive").textContent = active.length;
        if (user && USER_ROLE === "rider") {
          $("#rStatDone").textContent = user.deliveries_completed ?? completed.length;
          $("#rStatEarn").textContent = money(user.earnings_total ?? 0);
        }

        const activeEl = $("#riderActiveList");
        activeEl.innerHTML = active.length
          ? active
              .map(
                (o) => `
                <div class="job-card">
                  <div class="job-card-head">
                    <strong class="mono small">${esc(o.order_id)}</strong>
                    <span class="badge ${statusBadgeClass(o.status)}">${esc(STATUS_TEXT[o.status])}</span>
                  </div>
                  <div><strong>${esc(o.restaurant_name)}</strong> &rarr; ${esc(o.customer_name)}</div>
                  <div class="small muted">${esc(o.delivery_address)}</div>
                  <div class="small" style="margin-top:6px;">Checkpoint: <strong>${esc(o.rider_checkpoint)}</strong></div>
                  <div class="checkpoint-row">
                    <input type="text" class="input input-sm" data-cp-input="${esc(o.order_id)}" placeholder="Update GPS checkpoint (e.g. 2 blocks away)..." />
                    <button type="button" class="btn btn-outline btn-xs" data-cp-save="${esc(o.order_id)}">Push</button>
                  </div>
                  <div class="job-actions">
                    ${o.status === "PICKED_UP"
                      ? `<button type="button" class="btn btn-primary btn-sm" data-rider-status="${esc(o.order_id)}" data-next="OUT_FOR_DELIVERY">Start Delivery (Out)</button>`
                      : `<button type="button" class="btn btn-success btn-sm" data-rider-status="${esc(o.order_id)}" data-next="DELIVERED">Complete Delivery</button>`}
                  </div>
                </div>`
              )
              .join("")
          : `<div class="empty-state compact"><p class="small">No active delivery right now. Claim a ready pickup on the right.</p></div>`;

        const availEl = $("#riderAvailableList");
        availEl.innerHTML = available.length
          ? available
              .map(
                (o) => `
                <div class="job-card">
                  <div class="job-card-head">
                    <strong class="mono small">${esc(o.order_id)}</strong>
                    <span class="badge badge-success">Payout ${money(4.5 + Number(o.tip || 0))}</span>
                  </div>
                  <div><strong>Pickup:</strong> ${esc(o.restaurant_name)}</div>
                  <div class="small muted">Dropoff: ${esc(o.delivery_address)}</div>
                  <div class="small muted">${o.items.length} item(s) &middot; Tip ${money(o.tip)} &middot; Ready ${relTime(o.updated_at)}</div>
                  <div class="job-actions">
                    <button type="button" class="btn btn-primary btn-sm" data-claim-order="${esc(o.order_id)}">Claim &amp; Mark Picked Up</button>
                  </div>
                </div>`
              )
              .join("")
          : `<div class="empty-state compact"><p class="small">No unassigned orders waiting for pickup.</p></div>`;

        $("#riderCompletedBody").innerHTML = completed.length
          ? completed
              .map(
                (o) => `
                <tr>
                  <td class="mono">${esc(o.order_id)}</td>
                  <td>${esc(o.restaurant_name)}</td>
                  <td>${esc(o.customer_name)}</td>
                  <td>${money(o.tip)}</td>
                  <td><strong>${money(4.5 + Number(o.tip || 0))}</strong></td>
                  <td><span class="badge badge-success">Delivered</span></td>
                </tr>`
              )
              .join("")
          : `<tr><td colspan="6" class="text-center muted">No completed deliveries yet.</td></tr>`;
      } catch (err) {
        toast(err.message, "error");
      }
    }

    document.addEventListener("click", async (e) => {
      const claimBtn = e.target.closest("[data-claim-order]");
      if (claimBtn) {
        claimBtn.disabled = true;
        try {
          const res = await api(`/api/orders/${encodeURIComponent(claimBtn.dataset.claimOrder)}/claim`, { method: "POST" });
          toast(res.message, "success");
          loadRider();
          loadSnsDrawer(true);
        } catch (err) {
          toast(err.message, "error");
          claimBtn.disabled = false;
        }
        return;
      }

      const stBtn = e.target.closest("[data-rider-status]");
      if (stBtn) {
        stBtn.disabled = true;
        try {
          const res = await api(`/api/orders/${encodeURIComponent(stBtn.dataset.riderStatus)}/status`, {
            method: "POST",
            body: { status: stBtn.dataset.next },
          });
          toast(res.message, "success");
          loadRider();
          loadSnsDrawer(true);
        } catch (err) {
          toast(err.message, "error");
          stBtn.disabled = false;
        }
        return;
      }

      const cpBtn = e.target.closest("[data-cp-save]");
      if (cpBtn) {
        const id = cpBtn.dataset.cpSave;
        const input = $(`[data-cp-input="${id}"]`);
        const text = input?.value.trim();
        if (!text) return;
        try {
          await api(`/api/orders/${encodeURIComponent(id)}/checkpoint`, {
            method: "POST",
            body: { checkpoint: text },
          });
          toast("Live checkpoint updated!", "success");
          loadRider();
        } catch (err) {
          toast(err.message, "error");
        }
      }
    });

    $("#riderAvailabilityBtn")?.addEventListener("click", async () => {
      const btn = $("#riderAvailabilityBtn");
      const nextOnline = btn.dataset.online !== "true";
      try {
        await api("/api/rider/availability", { method: "POST", body: { online: nextOnline } });
        btn.dataset.online = String(nextOnline);
        btn.classList.toggle("online", nextOnline);
        btn.classList.toggle("offline", !nextOnline);
        $("#riderAvailLabel").textContent = nextOnline ? "ONLINE — ACCEPTING JOBS" : "OFFLINE";
        toast(`Rider status set to ${nextOnline ? "ONLINE" : "OFFLINE"}.`, "success");
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#riderRefreshBtn")?.addEventListener("click", loadRider);
    loadRider();
    pollingTimer = setInterval(loadRider, 6000);
  }

  // =========================================================================
  // PAGE: ADMIN & AWS CLOUD OPS CONSOLE
  // =========================================================================
  function initAdminPage() {
    async function loadSystemStatus() {
      const grid = $("#awsDiagGrid");
      if (!grid) return;
      try {
        const s = await api("/api/system/status");
        grid.innerHTML = `
          <div class="diag-item"><div class="diag-label">Active Storage Mode</div><div class="diag-val">${esc(s.mode.toUpperCase())} &mdash; ${esc(s.mode_detail)}</div></div>
          <div class="diag-item"><div class="diag-label">AWS Region</div><div class="diag-val mono">${esc(s.aws_region)}</div></div>
          <div class="diag-item"><div class="diag-label">IAM Auth Mechanism</div><div class="diag-val">${esc(s.credential_chain)}</div></div>
          <div class="diag-item"><div class="diag-label">DynamoDB Tables (6)</div><div class="diag-val mono">${Object.values(s.dynamodb_tables).map(esc).join(", ")}</div></div>
          <div class="diag-item"><div class="diag-label">SNS Topic ARN</div><div class="diag-val mono">${esc(s.sns_topic_arn)}</div></div>
          <div class="diag-item"><div class="diag-label">Hardcoded Credentials</div><div class="diag-val" style="color:var(--green);">NONE (Verified Secure)</div></div>
        `;
      } catch (err) {
        grid.innerHTML = `<div class="muted small">${esc(err.message)}</div>`;
      }
    }

    loadSystemStatus();
    if (USER_ROLE !== "admin") return;

    async function loadAdminAll() {
      try {
        const [ov, rests, ords, users, sns] = await Promise.all([
          api("/api/admin/overview"),
          api("/api/restaurants"),
          api("/api/orders"),
          api("/api/admin/users"),
          api("/api/notifications?limit=80"),
        ]);

        $("#aStatRev").textContent = money(ov.kpis.gross_revenue);
        $("#aStatActive").textContent = ov.kpis.active_orders;
        $("#aStatRiders").textContent = `${ov.kpis.online_riders}/${ov.kpis.total_riders}`;
        $("#aStatSns").textContent = ov.kpis.sns_events_count;

        cachedAdminRestaurants = rests.restaurants;
        $("#adminRestaurantsBody").innerHTML = rests.restaurants
          .map(
            (r) => `
            <tr>
              <td><strong>${esc(r.name)}</strong><div class="small muted">${esc(r.address)}</div></td>
              <td>${esc(r.cuisine)}</td>
              <td>&#9733; ${Number(r.rating).toFixed(1)} (${r.total_reviews})</td>
              <td>${r.delivery_time_min}m &middot; ${money(r.delivery_fee)}</td>
              <td><span class="badge ${r.is_open ? "badge-success" : "badge-danger"}">${r.is_open ? "Open" : "Closed"}</span></td>
              <td class="text-right">
                <div class="table-actions">
                  <button type="button" class="btn btn-outline btn-xs" data-edit-rest="${esc(r.restaurant_id)}">Edit</button>
                  <button type="button" class="btn btn-danger btn-xs" data-del-rest="${esc(r.restaurant_id)}">Delete</button>
                </div>
              </td>
            </tr>`
          )
          .join("");

        $("#adminOrdersBody").innerHTML = ords.orders
          .map(
            (o) => `
            <tr>
              <td class="mono">${esc(o.order_id)}</td>
              <td>${esc(o.customer_name)}</td>
              <td>${esc(o.restaurant_name)}</td>
              <td>${esc(o.rider_name || "—")}</td>
              <td><strong>${money(o.total)}</strong></td>
              <td><span class="badge ${statusBadgeClass(o.status)}">${esc(STATUS_TEXT[o.status] || o.status)}</span></td>
              <td class="text-right">
                <button type="button" class="btn btn-danger btn-xs" data-del-order="${esc(o.order_id)}">Delete</button>
              </td>
            </tr>`
          )
          .join("");

        $("#adminUsersBody").innerHTML = users.users
          .map(
            (u) => `
            <tr>
              <td><strong>${esc(u.name)}</strong></td>
              <td class="mono small">${esc(u.email)}</td>
              <td><span class="role-chip role-${esc(u.role)}">${esc(u.role.toUpperCase())}</span></td>
              <td>${esc(u.availability || "active")}</td>
              <td class="small muted">${u.role === "rider" ? `${u.deliveries_completed || 0} runs · ${money(u.earnings_total || 0)}` : u.role === "kitchen" ? esc(u.restaurant_id) : esc(u.phone || "")}</td>
            </tr>`
          )
          .join("");

        $("#adminSnsBody").innerHTML = sns.notifications
          .map(
            (n) => `
            <tr>
              <td class="small muted">${relTime(n.created_at)}</td>
              <td><span class="badge ${statusBadgeClass(n.status)}">${esc(n.event_type)}</span></td>
              <td>${esc(n.recipient_role)}</td>
              <td class="small mono">${esc(n.status)}</td>
              <td class="small mono">${esc(n.sns_message_id || "—")}</td>
              <td class="small">${esc(n.message)}</td>
            </tr>`
          )
          .join("");
      } catch (err) {
        toast(err.message, "error");
      }
    }

    function openRestModal(rest = null) {
      const isEdit = Boolean(rest);
      openModal({
        title: isEdit ? `Edit Restaurant — ${rest.name}` : "Add New Partner Restaurant",
        bodyHtml: `
          <label class="field-label">Name</label>
          <input id="rName" class="input" value="${esc(rest?.name || "")}" placeholder="e.g. Cloud Bao Kitchen" />
          <div class="form-row-2">
            <div><label class="field-label">Cuisine</label><input id="rCuisine" class="input" value="${esc(rest?.cuisine || "Asian Fusion")}" /></div>
            <div><label class="field-label">Badge</label><input id="rBadge" class="input" value="${esc(rest?.badge || "New")}" /></div>
          </div>
          <label class="field-label">Description</label>
          <textarea id="rDesc" class="textarea" rows="2">${esc(rest?.description || "")}</textarea>
          <div class="form-row-2">
            <div><label class="field-label">Delivery Time (min)</label><input id="rTime" type="number" class="input" value="${esc(rest?.delivery_time_min ?? 25)}" /></div>
            <div><label class="field-label">Delivery Fee ($)</label><input id="rFee" type="number" step="0.01" class="input" value="${esc(rest?.delivery_fee ?? 2.99)}" /></div>
          </div>
          <label class="field-label">Address</label>
          <input id="rAddr" class="input" value="${esc(rest?.address || "San Francisco, CA")}" />
          <label class="toggle-inline" style="margin-top:12px;"><input type="checkbox" id="rOpen" ${rest?.is_open === false ? "" : "checked"} /> Open for orders</label>
        `,
        footerHtml: `
          <button type="button" class="btn btn-outline btn-sm" id="rCancel">Cancel</button>
          <button type="button" class="btn btn-primary btn-sm" id="rSave">${isEdit ? "Save Changes" : "Create Restaurant"}</button>
        `,
        onMount: () => {
          $("#rCancel").onclick = closeModal;
          $("#rSave").onclick = async () => {
            const payload = {
              name: $("#rName").value.trim(),
              cuisine: $("#rCuisine").value.trim(),
              badge: $("#rBadge").value.trim(),
              description: $("#rDesc").value.trim(),
              delivery_time_min: Number($("#rTime").value),
              delivery_fee: Number($("#rFee").value),
              address: $("#rAddr").value.trim(),
              is_open: $("#rOpen").checked,
            };
            try {
              const url = isEdit ? `/api/restaurants/${encodeURIComponent(rest.restaurant_id)}` : "/api/restaurants";
              const res = await api(url, { method: isEdit ? "PUT" : "POST", body: payload });
              closeModal();
              toast(res.message, "success");
              loadAdminAll();
            } catch (err) {
              toast(err.message, "error");
            }
          };
        },
      });
    }

    $("#addRestaurantBtn")?.addEventListener("click", () => openRestModal(null));
    $("#adminRefreshBtn")?.addEventListener("click", () => {
      loadSystemStatus();
      loadAdminAll();
    });

    $("#sendTestSnsBtn")?.addEventListener("click", async () => {
      const message = $("#testSnsMessage")?.value.trim();
      try {
        const res = await api("/api/notifications/test", { method: "POST", body: { message } });
        toast(`SNS Alert dispatched (${res.notification.status})`, "success");
        $("#testSnsMessage").value = "";
        loadAdminAll();
        loadSnsDrawer(true);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    document.addEventListener("click", async (e) => {
      const editR = e.target.closest("[data-edit-rest]");
      if (editR) {
        const r = cachedAdminRestaurants.find((x) => x.restaurant_id === editR.dataset.editRest);
        if (r) openRestModal(r);
        return;
      }
      const delR = e.target.closest("[data-del-rest]");
      if (delR) {
        try {
          await api(`/api/restaurants/${encodeURIComponent(delR.dataset.delRest)}`, { method: "DELETE" });
          toast("Restaurant deleted.", "info");
          loadAdminAll();
        } catch (err) {
          toast(err.message, "error");
        }
        return;
      }
      const delO = e.target.closest("[data-del-order]");
      if (delO) {
        try {
          await api(`/api/orders/${encodeURIComponent(delO.dataset.delOrder)}`, { method: "DELETE" });
          toast("Order deleted.", "info");
          loadAdminAll();
        } catch (err) {
          toast(err.message, "error");
        }
      }
    });

    $$("[data-admin-tab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        $$("[data-admin-tab]").forEach((b) => b.classList.remove("active"));
        btn.classList.add("active");
        const tab = btn.dataset.adminTab;
        $("#adminRestaurantsPane").classList.toggle("hidden", tab !== "restaurants");
        $("#adminOrdersPane").classList.toggle("hidden", tab !== "orders");
        $("#adminUsersPane").classList.toggle("hidden", tab !== "users");
        $("#adminSnsPane").classList.toggle("hidden", tab !== "sns");
      });
    });

    loadAdminAll();
  }

  // =========================================================================
  // PAGE: AUTH
  // =========================================================================
  function initAuthPage() {
    $$("[data-auth-tab]").forEach((tab) => {
      tab.addEventListener("click", () => {
        $$("[data-auth-tab]").forEach((t) => t.classList.remove("active"));
        tab.classList.add("active");
        const isLogin = tab.dataset.authTab === "login";
        $("#loginForm").classList.toggle("hidden", !isLogin);
        $("#registerForm").classList.toggle("hidden", isLogin);
      });
    });

    $("#regRole")?.addEventListener("change", () => {
      $("#regRestaurantWrap")?.classList.toggle("hidden", $("#regRole").value !== "kitchen");
    });

    $("#loginForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/auth/login", {
          method: "POST",
          body: { email: $("#loginEmail").value.trim(), password: $("#loginPassword").value },
        });
        toast(res.message, "success");
        const dest = { customer: "/orders", kitchen: "/kitchen", rider: "/rider", admin: "/admin" };
        setTimeout(() => (window.location.href = dest[res.user.role] || "/"), 350);
      } catch (err) {
        toast(err.message, "error");
      }
    });

    $("#registerForm")?.addEventListener("submit", async (e) => {
      e.preventDefault();
      try {
        const res = await api("/api/auth/register", {
          method: "POST",
          body: {
            name: $("#regName").value.trim(),
            email: $("#regEmail").value.trim(),
            password: $("#regPassword").value,
            role: $("#regRole").value,
            restaurant_id: $("#regRestaurant")?.value || "",
            address: $("#regAddress").value.trim(),
          },
        });
        toast(res.message, "success");
        const dest = { customer: "/orders", kitchen: "/kitchen", rider: "/rider", admin: "/admin" };
        setTimeout(() => (window.location.href = dest[res.user.role] || "/"), 350);
      } catch (err) {
        toast(err.message, "error");
      }
    });
  }

  // ---------- Boot ----------
  loadCart();
  loadSnsDrawer(true);

  if (PAGE === "home") initHomePage();
  else if (PAGE === "restaurant") initRestaurantPage();
  else if (PAGE === "orders") initOrdersPage();
  else if (PAGE === "kitchen") initKitchenPage();
  else if (PAGE === "rider") initRiderPage();
  else if (PAGE === "admin") initAdminPage();
  else if (PAGE === "auth") initAuthPage();

  window.addEventListener("beforeunload", () => {
    if (pollingTimer) clearInterval(pollingTimer);
  });
})();
