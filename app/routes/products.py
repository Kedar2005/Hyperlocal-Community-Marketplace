"""Products Blueprint: browse, search, details, CRUD, my listings, contact."""

from flask import (
    Blueprint,
    current_app,
    flash,
    g,
    redirect,
    render_template,
    request,
    url_for,
)

from app.constants import CATEGORIES, CONDITIONS, PRODUCT_TYPES, REPORT_REASONS
from app.services.favorite_service import get_user_favorite_ids, is_product_favorited
from app.services.location_service import find_nearby_products, get_distinct_locations
from app.services.product_service import (
    create_product,
    delete_product,
    get_product_by_id,
    list_products,
    list_user_products,
    update_product,
)
from app.services.request_service import get_active_request_for_buyer
from app.services.review_service import (
    get_seller_rating_summary,
    get_user_review_for_seller,
    list_seller_reviews,
)
from app.utils.decorators import login_required
from app.utils.location import (
    DEFAULT_RADIUS_KM,
    RADIUS_OPTIONS_KM,
    parse_coordinates,
    validate_min_distance_km,
    validate_radius_km,
)
from app.utils.security import parse_object_id
from app.utils.uploads import delete_image_file, save_image_upload
from app.utils.validators import OWNER_EDITABLE_STATUSES, validate_product_input

products_bp = Blueprint("products", __name__)


@products_bp.route("/products")
def list_view():
    search = request.args.get("search", "").strip()
    category = request.args.get("category", "").strip()
    product_type = request.args.get("product_type", "").strip()
    condition = request.args.get("condition", "").strip()
    location = request.args.get("location", "").strip()
    city = request.args.get("city", "").strip()
    area = request.args.get("area", "").strip()
    raw_lat = request.args.get("lat", "").strip()
    raw_lng = request.args.get("lng", "").strip()
    raw_radius = request.args.get("radius", "").strip()
    raw_min_dist = request.args.get("min_distance", "").strip()
    sort = request.args.get("sort", "").strip()
    page = request.args.get("page", 1, type=int) or 1

    if category not in CATEGORIES:
        category = ""
    if product_type not in PRODUCT_TYPES:
        product_type = ""
    if condition not in CONDITIONS:
        condition = ""

    lat, lng, coord_err = parse_coordinates(raw_lat, raw_lng)
    radius_km, radius_err = validate_radius_km(raw_radius, default=DEFAULT_RADIUS_KM)
    min_dist_km, min_err = validate_min_distance_km(raw_min_dist, radius_km)

    nearby_active = False
    geo_error = None
    if raw_lat or raw_lng:
        if coord_err:
            flash(coord_err, "error")
            geo_error = coord_err
        elif radius_err:
            flash(radius_err, "error")
            geo_error = radius_err
        elif min_err:
            flash(min_err, "error")
            geo_error = min_err
        elif lat is not None and lng is not None:
            nearby_active = True

    allowed_sorts = (
        ("distance", "newest", "oldest", "price_low", "price_high")
        if nearby_active
        else ("newest", "oldest", "price_low", "price_high")
    )
    if sort not in allowed_sorts:
        sort = "distance" if nearby_active else "newest"

    if nearby_active:
        pagination, search_err = find_nearby_products(
            lat=lat,
            lng=lng,
            radius_km=radius_km,
            min_distance_km=min_dist_km,
            search=search,
            category=category,
            product_type=product_type,
            condition=condition,
            location=location,
            city=city,
            area=area,
            sort=sort,
            page=page,
            per_page=current_app.config["ITEMS_PER_PAGE"],
        )
        if search_err:
            flash(search_err, "error")
            geo_error = search_err
    else:
        pagination = list_products(
            search=search,
            category=category,
            product_type=product_type,
            condition=condition,
            location=location,
            city=city,
            area=area,
            sort=sort,
            page=page,
            per_page=current_app.config["ITEMS_PER_PAGE"],
        )

    fav_ids = set()
    if g.get("current_user") is not None:
        fav_ids = get_user_favorite_ids(g.current_user["_id"])

    cities, areas = get_distinct_locations()

    def _build_url(target_page=None):
        default_sort = "distance" if nearby_active else "newest"
        return url_for(
            "products.list_view",
            search=search or None,
            category=category or None,
            product_type=product_type or None,
            condition=condition or None,
            location=location or None,
            city=city or None,
            area=area or None,
            lat=f"{lat}" if nearby_active else None,
            lng=f"{lng}" if nearby_active else None,
            radius=f"{radius_km:g}" if nearby_active else None,
            min_distance=f"{min_dist_km:g}" if (nearby_active and min_dist_km > 0) else None,
            sort=sort if sort != default_sort else None,
            page=target_page if (target_page and target_page > 1) else None,
        )

    return render_template(
        "products.html",
        products=pagination.items,
        pagination=pagination,
        search=search,
        category=category,
        product_type=product_type,
        condition=condition,
        location=location,
        city=city,
        area=area,
        cities=cities,
        areas=areas,
        nearby_active=nearby_active,
        selected_lat=f"{lat}" if nearby_active else "",
        selected_lng=f"{lng}" if nearby_active else "",
        selected_radius=radius_km,
        selected_min_distance=min_dist_km,
        radius_options=RADIUS_OPTIONS_KM,
        geo_error=geo_error,
        sort=sort,
        fav_ids=fav_ids,
        next_url=_build_url(pagination.page),
        page_url=_build_url,
    )


@products_bp.route("/product/<product_id>")
def details(product_id):
    if parse_object_id(product_id) is None:
        return render_template("404.html"), 404

    product, _ = get_product_by_id(product_id)
    if not product:
        return render_template("404.html"), 404

    is_fav = False
    user_review = None
    user_request = None
    if g.get("current_user") is not None:
        is_fav = is_product_favorited(g.current_user["_id"], product["_id"])
        if product["owner_id"]:
            user_review = get_user_review_for_seller(
                g.current_user["_id"], product["owner_id"]
            )
        if str(g.current_user["_id"]) != product["owner_id"]:
            user_request = get_active_request_for_buyer(
                g.current_user["_id"], product["_id"]
            )

    seller_rating = get_seller_rating_summary(product["owner_id"])
    reviews = list_seller_reviews(product["owner_id"], limit=5)

    return render_template(
        "product_details.html",
        product=product,
        is_fav=is_fav,
        seller_rating=seller_rating,
        reviews=reviews,
        user_review=user_review,
        user_request=user_request,
        report_reasons=REPORT_REASONS,
    )


@products_bp.route("/add-product", methods=["GET", "POST"])
@login_required
def add():
    if request.method == "POST":
        cleaned, errors = validate_product_input(request.form, include_status=False)
        if errors:
            for err in errors:
                flash(err, "error")
            return render_template(
                "add_product.html", form_data=request.form.to_dict()
            ), 400

        upload_folder = current_app.config["UPLOAD_FOLDER"]
        uploaded_name, upload_err = save_image_upload(
            request.files.get("image"), upload_folder
        )
        if upload_err:
            flash(upload_err, "error")
            return render_template(
                "add_product.html", form_data=request.form.to_dict()
            ), 400

        product, err = create_product(g.current_user, cleaned, uploaded_name)
        if err:
            if uploaded_name:
                delete_image_file(uploaded_name, upload_folder)
            flash(err, "error")
            return render_template(
                "add_product.html", form_data=request.form.to_dict()
            ), 500

        flash(f"'{product['title']}' has been listed successfully!", "success")
        return redirect(url_for("products.details", product_id=product["id"]))

    return render_template("add_product.html", form_data={})


@products_bp.route("/edit-product/<product_id>", methods=["GET", "POST"])
@login_required
def edit(product_id):
    if parse_object_id(product_id) is None:
        return render_template("404.html"), 404

    product, _ = get_product_by_id(product_id)
    if not product:
        return render_template("404.html"), 404

    if product["owner_id"] != str(g.current_user["_id"]):
        return render_template("403.html"), 403

    if request.method == "POST":
        cleaned, errors = validate_product_input(request.form, include_status=True)
        if errors:
            for err in errors:
                flash(err, "error")
            return render_template(
                "edit_product.html",
                product=product,
                form_data=request.form.to_dict(),
                owner_statuses=OWNER_EDITABLE_STATUSES,
            ), 400

        upload_folder = current_app.config["UPLOAD_FOLDER"]
        new_image, upload_err = save_image_upload(
            request.files.get("image"), upload_folder
        )
        if upload_err:
            flash(upload_err, "error")
            return render_template(
                "edit_product.html",
                product=product,
                form_data=request.form.to_dict(),
                owner_statuses=OWNER_EDITABLE_STATUSES,
            ), 400

        updated, old_image, err = update_product(
            product_id, g.current_user["_id"], cleaned, new_image
        )
        if err == "Forbidden":
            if new_image:
                delete_image_file(new_image, upload_folder)
            return render_template("403.html"), 403
        if err == "Listing not found.":
            if new_image:
                delete_image_file(new_image, upload_folder)
            return render_template("404.html"), 404
        if err and "hidden by moderation" in err:
            if new_image:
                delete_image_file(new_image, upload_folder)
            flash(err, "error")
            return render_template("403.html"), 403
        if err:
            if new_image:
                delete_image_file(new_image, upload_folder)
            flash(err, "error")
            return render_template(
                "edit_product.html",
                product=product,
                form_data=request.form.to_dict(),
                owner_statuses=OWNER_EDITABLE_STATUSES,
            ), 500

        if old_image and old_image != new_image:
            delete_image_file(old_image, upload_folder)

        flash(f"'{updated['title']}' has been updated.", "success")
        return redirect(url_for("products.my_products"))

    return render_template(
        "edit_product.html",
        product=product,
        form_data=None,
        owner_statuses=OWNER_EDITABLE_STATUSES,
    )


@products_bp.route("/delete-product/<product_id>", methods=["POST"])
@login_required
def delete(product_id):
    if parse_object_id(product_id) is None:
        return render_template("404.html"), 404

    images, title, err = delete_product(product_id, g.current_user["_id"])
    if err == "Forbidden":
        return render_template("403.html"), 403
    if err == "Listing not found.":
        return render_template("404.html"), 404
    if err:
        flash(err, "error")
        return redirect(url_for("products.my_products"))

    upload_folder = current_app.config["UPLOAD_FOLDER"]
    for img in images:
        delete_image_file(img, upload_folder)

    flash(f"'{title}' has been deleted.", "success")
    return redirect(url_for("products.my_products"))


@products_bp.route("/my-products")
@login_required
def my_products():
    items = list_user_products(g.current_user["_id"])
    sell_count = sum(1 for p in items if p["product_type"] == "Sell")
    rent_count = sum(1 for p in items if p["product_type"] == "Rent")
    donate_count = sum(1 for p in items if p["product_type"] == "Donate")

    return render_template(
        "my_products.html",
        products=items,
        sell_count=sell_count,
        rent_count=rent_count,
        donate_count=donate_count,
    )


@products_bp.route("/contact/<product_id>")
@login_required
def contact_seller(product_id):
    if parse_object_id(product_id) is None:
        return render_template("404.html"), 404

    product, seller_doc = get_product_by_id(
        product_id, include_owner_contact=True
    )
    if not product:
        return render_template("404.html"), 404

    if product["owner_id"] == str(g.current_user["_id"]):
        flash("This is your own listing.", "info")
        return redirect(url_for("products.details", product_id=product_id))

    # Never expose raw seller email/phone; keep buyer-seller contact private via messaging.
    return render_template(
        "contact_seller.html",
        product=product,
        seller_email=None,
        seller_phone=None,
        seller_domain=seller_doc.get("domain") if seller_doc else None,
        use_private_messaging=True,
    )
