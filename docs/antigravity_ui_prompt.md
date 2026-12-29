# Task: Redesign the UI of my Hyperlocal Marketplace

## Project
A neighbourhood marketplace where people sell, rent and donate items.
Stack: Flask + Jinja templates, one stylesheet (`static/css/style.css`), vanilla JS
(`static/js/`), MongoDB, Flask-SocketIO chat. Do NOT add React, Tailwind, Bootstrap
or a build step. Change only templates, CSS and front-end JS.

## Design idea: "The neighbourhood noticeboard"
It should feel like a well-run local bazaar and society noticeboard, designed by a
person for this community. It is not a SaaS landing page. What matters on screen:
the item photo, the price, how near it is, and who is giving it.

### Colour tokens (replace the current blue theme)
- Background `#EEF0EA`, surface `#FBFCF8`, ink `#16211C`, muted `#56635C`
- Brand bottle green `#14553B`
- Marigold `#F2B21B` for highlights and the main call to action (dark text on it)
- Listing types: Sell = green `#14553B`, Rent = indigo `#2747A6`, Donate = vermilion `#B83A26`
- Lines: 1.5px solid ink at low opacity. Almost no shadows.

### Type
- `Anek Latin` (Google Fonts) for everything, replacing Poppins.
  Condensed heavy widths for prices and page titles, normal width for body text.
- Left-aligned headings. Sentence case. No gradient text.

### Signature elements (use these, and keep everything else quiet)
1. Price tag: price sits on a small swing-tag shape with a punched hole, overlapping the photo edge.
2. Type stamp: "For sale", "For rent", "Free" as a slightly rotated rubber stamp.
3. Distance line: where the template already has `distance_label`, show it prominently
   next to the locality. Never invent distances, counts, ratings or testimonials.

## Do NOT (these make a UI look AI-generated)
- Purple/blue gradients, glassmorphism, glowing blobs, neon
- A centred hero with a pill label, two buttons and three stats
- Rows of identical icon + heading + text cards
- Rounded corners and soft shadows on everything
- An icon beside every link, heading and button; emojis as icons
- Fade-in-on-scroll and hover lift on every card
- Filler copy such as "Discover great deals" or "Join our community today"

## Page by page
- **Navbar:** logo wordmark, Browse, a single "Post an item" button (leading to Sell /
  Rent / Donate), Saved, Messages, notifications, account menu. Put My listings and
  Requests in the account menu. On mobile, a bottom tab bar.
- **Home:** replace the gradient hero with a compact search (item + area) and real recent
  listings visible without scrolling. Categories become a horizontal signboard strip.
  Merge "What can you do" and "How it works" into one short, plain section.
- **Browse:** filters in a left column on desktop and a bottom sheet on mobile.
  Hide manual latitude/longitude under "Advanced". Show active filters as removable chips.
- **Product card:** 4:5 photo, price tag, type stamp, title (2 lines max), locality,
  distance, seller. The whole card is clickable; remove the "View" button.
- **Product details:** large gallery left; price, request button and seller block right.
  Sticky action bar on mobile.
- **Messages:** item thumbnail and title pinned at the top of each chat.
- **Dashboard:** lead with things needing action (pending requests, unread messages),
  then listings. Drop decorative stat cards.
- **Forms:** one column, labels above fields, clear errors, photo upload with previews.
- **Empty and error states:** short, specific text with one next step.
- **Admin:** same tokens, dense tables, no decoration.

## Must not break
- Keep all routes, Jinja logic, `url_for` calls, CSRF tokens and POST forms.
- Keep form field `name`s, element `id`s, `data-*` attributes and any class that
  `static/js/*.js` reads or creates (search the JS before renaming anything).
- Keep the Font Awesome and Socket.IO tags with their `integrity` hashes unchanged
  (the security tests check them). Use fewer icons rather than swapping the library.
- Move inline `style=""` attributes into `style.css` classes.
- Do not open, print or edit `.env`.

## Quality bar
- Works at 360px, 768px and 1280px with no horizontal scrolling.
- Visible keyboard focus, text contrast at least 4.5:1, respects reduced motion.

## How to work
1. Read all templates, CSS and JS. Send me a short plan and wait for my approval.
2. Build the tokens, `base.html` and the product card first. Show me browser
   screenshots at desktop and mobile widths, then wait.
3. Continue page by page: Home, Browse, Details, Forms, Messages, Dashboard, Admin.
4. After each page, run `pytest` and fix anything that fails.
5. At the end, critique your own screenshots against the "Do NOT" list and fix what matches.
