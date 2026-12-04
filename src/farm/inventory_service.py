"""Inventory Service - Warehouse, products, import/export (Kho cám + thuốc)."""

from typing import Optional
from src.services.database.db import db
from src.sync.sync_service import sync_service


class InventoryService:

    # ── Warehouses ────────────────────────────────────

    async def list_warehouses(self, warehouse_type: str = None,
                              barn_id: str = None,
                              farm_id: str = None) -> list[dict]:
        """List warehouses with optional filters."""
        conditions = ["active = TRUE"]
        params = []
        idx = 1

        if warehouse_type:
            conditions.append(f"warehouse_type = ${idx}")
            params.append(warehouse_type)
            idx += 1
        if barn_id:
            conditions.append(f"(barn_id = ${idx} OR barn_id IS NULL)")
            params.append(barn_id)
            idx += 1
        if farm_id:
            conditions.append(f"farm_id = ${idx}")
            params.append(farm_id)
            idx += 1

        where = f"WHERE {' AND '.join(conditions)}"
        rows = await db.fetch(
            f"SELECT * FROM warehouses {where} ORDER BY barn_id NULLS FIRST, name",
            *params,
        )
        return [dict(r) for r in rows]

    async def get_warehouse(self, warehouse_id: str) -> Optional[dict]:
        row = await db.fetchrow(
            "SELECT * FROM warehouses WHERE id = $1", warehouse_id
        )
        return dict(row) if row else None

    async def create_warehouse(self, data: dict) -> dict:
        """Create a warehouse.

        Business rules:
        - code must be unique
        - farm_id defaults to 'farm-01'
        - is_central = TRUE if barn_id is NULL
        """
        # Check if code exists
        existing = await db.fetchval(
            "SELECT 1 FROM warehouses WHERE code = $1", data.get("code")
        )
        if existing:
            return {"ok": False, "message": f"Warehouse code '{data['code']}' already exists"}

        if not data.get("code"):
            return {"ok": False, "message": "Warehouse code is required"}
        if not data.get("name"):
            return {"ok": False, "message": "Warehouse name is required"}

        farm_id = data.get("farm_id", "farm-01")
        is_central = data.get("barn_id") is None

        row = await db.fetchrow(
            """INSERT INTO warehouses (code, name, warehouse_type, barn_id, farm_id,
                                     description, is_central, active)
            VALUES ($1, $2, $3, $4, $5, $6, $7, $8)
            RETURNING *""",
            data["code"],
            data["name"],
            data.get("warehouse_type", "mixed"),
            data.get("barn_id"),
            farm_id,
            data.get("description"),
            is_central,
            data.get("active", True),
        )
        return {"ok": True, "warehouse": dict(row)}

    async def update_warehouse(self, warehouse_id: str, data: dict) -> dict:
        """Update warehouse fields."""
        existing = await self.get_warehouse(warehouse_id)
        if not existing:
            return {"ok": False, "message": "Warehouse not found"}

        # Recalculate is_central if barn_id changes
        barn_id = data.get("barn_id", existing.get("barn_id"))
        is_central = barn_id is None

        await db.execute(
            """UPDATE warehouses SET
                code = COALESCE($1, code),
                name = COALESCE($2, name),
                warehouse_type = COALESCE($3, warehouse_type),
                barn_id = $4,
                farm_id = COALESCE($5, farm_id),
                description = COALESCE($6, description),
                is_central = $7,
                active = COALESCE($8, active)
            WHERE id = $9""",
            data.get("code"),
            data.get("name"),
            data.get("warehouse_type"),
            barn_id,
            data.get("farm_id"),
            data.get("description"),
            is_central,
            data.get("active"),
            warehouse_id,
        )
        return {"ok": True, "warehouse": await self.get_warehouse(warehouse_id)}

    async def delete_warehouse(self, warehouse_id: str) -> dict:
        """Delete a warehouse. Cannot delete if has inventory."""
        inventory_count = await db.fetchval(
            "SELECT COUNT(*) FROM inventory WHERE warehouse_id = $1",
            warehouse_id
        )
        if inventory_count > 0:
            return {
                "ok": False,
                "message": f"Cannot delete: warehouse has {inventory_count} inventory records",
            }

        await db.execute("DELETE FROM warehouses WHERE id = $1", warehouse_id)
        return {"ok": True, "message": "Warehouse deleted"}

    # ── Warehouse Zones ────────────────────────────────

    async def list_warehouse_zones(self, warehouse_id: str = None) -> list[dict]:
        """List warehouse zones."""
        if warehouse_id:
            rows = await db.fetch(
                "SELECT * FROM warehouse_zones WHERE warehouse_id = $1::int ORDER BY name",
                warehouse_id,
            )
        else:
            rows = await db.fetch("SELECT * FROM warehouse_zones ORDER BY warehouse_id, name")
        return [dict(r) for r in rows]

    async def create_warehouse_zone(self, data: dict) -> dict:
        row = await db.fetchrow(
            """INSERT INTO warehouse_zones (warehouse_id, name, zone_type)
            VALUES ($1, $2, $3)
            RETURNING *""",
            data["warehouse_id"],
            data["name"],
            data.get("zone_type", "storage"),
        )
        return {"ok": True, "zone": dict(row)}

    async def delete_warehouse_zone(self, zone_id: int) -> dict:
        await db.execute("DELETE FROM warehouse_zones WHERE id = $1", zone_id)
        return {"ok": True, "message": "Zone deleted"}

    # ── Products ──────────────────────────────────────

    async def list_products(self, product_type: str = None) -> list[dict]:
        if product_type:
            rows = await db.fetch(
                "SELECT * FROM products WHERE product_type = $1 AND active = TRUE ORDER BY name",
                product_type,
            )
        else:
            rows = await db.fetch(
                "SELECT * FROM products WHERE active = TRUE ORDER BY product_type, name"
            )
        result = [dict(r) for r in rows]

        # Attach medication_unit_specs for medication/medicine products
        for p in result:
            if p.get('product_type') in ('medication', 'medicine'):
                specs = await db.fetch(
                    """SELECT * FROM medication_unit_specs
                    WHERE product_id = $1 AND active = TRUE
                    ORDER BY package_unit""",
                    p['id']
                )
                p['medication_unit_specs'] = [dict(s) for s in specs] if specs else []

        return result

    async def create_product(self, data: dict) -> dict:
        row = await db.fetchrow(
            """INSERT INTO products (code, name, product_type, unit, description)
            VALUES ($1, $2, $3, $4, $5) RETURNING *""",
            data["code"], data["name"], data["product_type"],
            data.get("unit", "kg"), data.get("description"),
        )
        return {"ok": True, "product": dict(row)}

    async def update_product(self, product_id: int, data: dict) -> dict:
        """PUT /products/{id} — cập nhật từng phần (chỉ field client gửi lên)."""
        fields = {k: v for k, v in data.items()
                  if k in ("code", "name", "product_type", "unit", "description",
                           "active", "min_stock_alert")}
        if not fields:
            return {"ok": False, "status": 400, "message": "Không có trường nào để cập nhật"}
        sets = ", ".join(f"{k} = ${i + 1}" for i, k in enumerate(fields))
        row = await db.fetchrow(
            f"UPDATE products SET {sets} WHERE id = ${len(fields) + 1} RETURNING *",
            *fields.values(), product_id,
        )
        if not row:
            return {"ok": False, "status": 404, "message": "Không tìm thấy sản phẩm"}
        return {"ok": True, "product": dict(row)}

    # 13 bảng có cột product_id — phải sạch trước khi xóa cứng (12 FK thật
    # + care_litters/inventory_alert_rules không FK nhưng vẫn gây reference treo).
    _PRODUCT_REF_TABLES = (
        "inventory", "inventory_transactions", "care_feeds", "care_medications",
        "feed_brands", "feed_types", "medications", "medication_unit_specs",
        "vaccine_programs", "equipment_types", "inventory_alerts",
        "inventory_alert_rules", "care_litters",
    )

    async def delete_product(self, product_id: int) -> dict:
        """DELETE /products/{id} — xóa cứng CH khi không còn dòng nào tham chiếu."""
        prod = await db.fetchrow("SELECT name FROM products WHERE id = $1", product_id)
        if not prod:
            return {"ok": False, "status": 404, "message": "Không tìm thấy sản phẩm"}
        counts = {}
        for table in self._PRODUCT_REF_TABLES:
            n = await db.fetchval(
                f"SELECT COUNT(*) FROM {table} WHERE product_id = $1", product_id)
            if n:
                counts[table] = n
        if counts:
            detail = ", ".join(f"{t}: {n}" for t, n in counts.items())
            return {"ok": False, "status": 409,
                    "message": f"Không thể xóa — sản phẩm đang được tham chiếu ({detail}). "
                               "Nếu ngừng dùng, hãy tắt active thay vì xóa."}
        await db.execute("DELETE FROM products WHERE id = $1", product_id)
        return {"ok": True, "deleted_id": product_id, "name": prod["name"]}

    # ── Inventory (Tồn kho) ──────────────────────────

    async def get_stock(self, warehouse_id: int = None,
                        product_type: str = None) -> list[dict]:
        """Get current stock levels."""
        conditions = []
        params = []
        idx = 1

        if warehouse_id:
            conditions.append(f"i.warehouse_id = ${idx}")
            params.append(warehouse_id)
            idx += 1
        if product_type:
            conditions.append(f"p.product_type = ${idx}")
            params.append(product_type)
            idx += 1

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        rows = await db.fetch(
            f"""SELECT i.*, p.name as product_name, p.code as product_code,
                       p.product_type, p.unit,
                       w.name as warehouse_name, w.barn_id
            FROM inventory i
            JOIN products p ON i.product_id = p.id
            JOIN warehouses w ON i.warehouse_id = w.id
            {where}
            ORDER BY w.barn_id NULLS FIRST, p.name""",
            *params,
        )
        return [dict(r) for r in rows]

    # ── Import (Nhập kho) ─────────────────────────────

    async def _get_kg_per_bag(self, product_id: int) -> Optional[float]:
        """Lấy kg_per_bag từ feed_brands hoặc product."""
        # Thử feed_brands trước (qua product_id link)
        kg = await db.fetchval(
            "SELECT kg_per_bag FROM feed_brands WHERE product_id = $1", product_id
        )
        if kg:
            return float(kg)
        # Thử products.unit (nếu là feed thì có thể lưu kg_per_bag)
        return None

    async def _convert_to_kg(self, product_id: int, quantity: float, unit_size: float, unit_size_type: str) -> float:
        """Convert bao sang kg nếu cần."""
        if unit_size_type == 'bag' and unit_size and unit_size > 0:
            kg_per_bag = await self._get_kg_per_bag(product_id)
            if kg_per_bag:
                return unit_size * kg_per_bag
            # Nếu không tìm thấy kg_per_bag, giả định 25kg/bao
            return unit_size * 25.0
        return quantity

    async def _get_medication_unit_specs(self, product_id: int) -> Optional[dict]:
        """Lấy medication unit specs từ bảng medication_unit_specs."""
        row = await db.fetchrow(
            """SELECT * FROM medication_unit_specs
            WHERE product_id = $1 AND active = TRUE
            LIMIT 1""",
            product_id
        )
        return dict(row) if row else None

    async def _convert_to_base_unit(self, product_id: int, quantity: float, unit_size: float, unit_size_type: str) -> float:
        """Convert package (chai/lo) sang base_unit (ml/gram) nếu cần."""
        if unit_size_type == 'package' and unit_size and unit_size > 0:
            specs = await self._get_medication_unit_specs(product_id)
            if specs and specs.get('package_size'):
                return unit_size * float(specs['package_size'])
            # Nếu không có specs, giả định 1:1
            return unit_size
        return quantity

    async def import_stock(self, data: dict) -> dict:
        """Import goods into warehouse.

        Nguồn sự thật giá (giai đoạn 2): nếu client gửi total_price, backend
        TỰ tính unit_price = total_price / quantity_kg (VND/kg) — unit_price
        client gửi bị bỏ qua. Không có total_price → giữ unit_price như gửi.
        unit_size_type='bag' → quantity_kg suy từ số bao × kg_per_bag (brand)."""
        unit_size = data.get("unit_size")
        unit_size_type = data.get("unit_size_type", 'kg')
        product_id = data["product_id"]

        # Nếu nhập bằng bao (feed) và có unit_size, tính quantity từ unit_size
        if unit_size_type == 'bag' and unit_size and unit_size > 0:
            quantity_kg = await self._convert_to_kg(product_id, 0, unit_size, unit_size_type)
        # Nếu nhập bằng chai/lọ (medication) và có unit_size, tính quantity từ unit_size
        elif unit_size_type == 'package' and unit_size and unit_size > 0:
            quantity_kg = await self._convert_to_base_unit(product_id, 0, unit_size, unit_size_type)
        else:
            quantity_kg = await self._convert_to_kg(
                product_id, abs(data.get("quantity") or 0), unit_size or abs(data.get("quantity") or 0), unit_size_type
            )

        total_price = data.get("total_price")
        unit_price = data.get("unit_price")
        if total_price is not None and quantity_kg and quantity_kg > 0:
            unit_price = float(total_price) / quantity_kg   # chuẩn hóa: VND/kg

        # Create transaction
        # unit_size must be stored as string since the column is VARCHAR
        await db.execute(
            """INSERT INTO inventory_transactions
            (warehouse_id, product_id, transaction_type, quantity,
             reference_type, supplier, unit_price, batch_number,
             expiry_date, notes, created_by, unit_size, unit_size_type,
             unit, total_price)
            VALUES ($1, $2, 'import', $3, 'purchase', $4, $5, $6, $7, $8, $9, $10, $11, $12, $13)""",
            data["warehouse_id"], data["product_id"], quantity_kg,
            data.get("supplier"), unit_price,
            data.get("batch_number"), data.get("expiry_date"),
            data.get("notes"), data.get("created_by"),
            str(unit_size) if unit_size is not None else None, unit_size_type,
            data.get("unit"), total_price,
        )

        # Update inventory
        await db.execute(
            """INSERT INTO inventory (warehouse_id, product_id, quantity, updated_at)
            VALUES ($1, $2, $3, NOW())
            ON CONFLICT (warehouse_id, product_id)
            DO UPDATE SET quantity = inventory.quantity + $3, updated_at = NOW()""",
            data["warehouse_id"], data["product_id"], quantity_kg,
        )

        # Queue sync to cloud
        payload = {
            "warehouse_id": data["warehouse_id"],
            "product_id": data["product_id"],
            "transaction_type": "import",
            "quantity": quantity_kg,
            "unit_size": unit_size,
            "unit_size_type": unit_size_type,
            "supplier": data.get("supplier"),
            "unit_price": unit_price,
            "unit": data.get("unit"),
            "total_price": total_price,
            "batch_number": data.get("batch_number"),
            "expiry_date": data.get("expiry_date"),
            "notes": data.get("notes"),
        }
        await sync_service.queue_change("inventory_transactions", f"{data['warehouse_id']}-{data['product_id']}-{quantity_kg}", "import", payload)

        return {"ok": True, "warehouse_id": data["warehouse_id"],
                "product_id": data["product_id"], "imported": quantity_kg,
                "packages": unit_size if unit_size_type == 'package' else None,
                "bags": unit_size if unit_size_type == 'bag' else None}

    # ── Export (Xuất kho) ─────────────────────────────

    async def export_stock(self, data: dict) -> dict:
        """Export goods from warehouse. Returns error if insufficient stock."""
        unit_size = data.get("unit_size")
        unit_size_type = data.get("unit_size_type", 'kg')
        product_id = data["product_id"]

        # Nếu xuất bằng bao (feed) và có unit_size, tính quantity từ unit_size
        if unit_size_type == 'bag' and unit_size and unit_size > 0:
            quantity_kg = await self._convert_to_kg(product_id, 0, unit_size, unit_size_type)
        # Nếu xuất bằng chai/lọ (medication) và có unit_size, tính quantity từ unit_size
        elif unit_size_type == 'package' and unit_size and unit_size > 0:
            quantity_kg = await self._convert_to_base_unit(product_id, 0, unit_size, unit_size_type)
        else:
            quantity_kg = await self._convert_to_kg(
                product_id, abs(data.get("quantity") or 0), unit_size or abs(data.get("quantity") or 0), unit_size_type
            )

        # Check stock
        current = await db.fetchval(
            "SELECT quantity FROM inventory WHERE warehouse_id = $1 AND product_id = $2",
            data["warehouse_id"], data["product_id"],
        )
        if current is None or current < quantity_kg:
            return {"ok": False, "message": f"Không đủ tồn kho (hiện có: {current or 0} kg)"}

        # Create transaction
        # unit_size must be stored as string since the column is VARCHAR
        await db.execute(
            """INSERT INTO inventory_transactions
            (warehouse_id, product_id, transaction_type, quantity,
             reference_type, reference_id, notes, created_by, unit_size, unit_size_type,
             export_type)
            VALUES ($1, $2, 'export', $3, $4, $5, $6, $7, $8, $9, $10)""",
            data["warehouse_id"], data["product_id"], -quantity_kg,
            data.get("reference_type", "manual"), data.get("reference_id"),
            data.get("notes"), data.get("created_by"),
            str(unit_size) if unit_size is not None else None, unit_size_type,
            data.get("export_type"),
        )

        # Update inventory
        await db.execute(
            """UPDATE inventory SET quantity = quantity - $3, updated_at = NOW()
            WHERE warehouse_id = $1 AND product_id = $2""",
            data["warehouse_id"], data["product_id"], quantity_kg,
        )

        # Queue sync to cloud
        payload = {
            "warehouse_id": data["warehouse_id"],
            "product_id": data["product_id"],
            "transaction_type": "export",
            "quantity": -quantity_kg,
            "unit_size": unit_size,
            "unit_size_type": unit_size_type,
            "reference_type": data.get("reference_type", "manual"),
            "reference_id": data.get("reference_id"),
            "notes": data.get("notes"),
            "export_type": data.get("export_type"),
        }
        await sync_service.queue_change("inventory_transactions", f"{data['warehouse_id']}-{data['product_id']}-{-quantity_kg}", "export", payload)

        return {"ok": True, "exported": quantity_kg, "bags": unit_size if unit_size_type == 'bag' else None}

    # ── Transfer (Chuyển kho) ─────────────────────────

    async def transfer_stock(self, data: dict) -> dict:
        """Transfer goods between warehouses atomically.

        All 4 writes (export tx, source update, import tx, dest upsert)
        run in a single transaction. If any step fails, the entire transfer
        is rolled back — no partial state.
        """
        # ── Validation: no self-transfer ──
        if data.get("from_warehouse_id") == data.get("to_warehouse_id"):
            return {"ok": False, "message": "Không thể chuyển cho chính kho này"}

        # ── Validation: both warehouses must exist and be same type ──
        from_row = await db.fetchrow(
            "SELECT id, name, warehouse_type, active FROM warehouses WHERE id = $1",
            data["from_warehouse_id"],
        )
        to_row = await db.fetchrow(
            "SELECT id, name, warehouse_type, active FROM warehouses WHERE id = $1",
            data["to_warehouse_id"],
        )
        if not from_row:
            return {"ok": False, "message": "Kho nguồn không tồn tại"}
        if not to_row:
            return {"ok": False, "message": "Kho đích không tồn tại"}
        if not from_row["active"]:
            return {"ok": False, "message": f"Kho nguồn '{from_row['name']}' đang ngừng hoạt động"}
        if not to_row["active"]:
            return {"ok": False, "message": f"Kho đích '{to_row['name']}' đang ngừng hoạt động"}
        if from_row["warehouse_type"] != to_row["warehouse_type"]:
            return {"ok": False, "message": f"Chỉ chuyển giữa các kho cùng loại ({from_row['warehouse_type']} ≠ {to_row['warehouse_type']})"}

        unit_size = data.get("unit_size")
        unit_size_type = data.get("unit_size_type", 'kg')
        product_id = data["product_id"]

        # Nếu chuyển bằng bao (feed) và có unit_size, tính quantity từ unit_size
        if unit_size_type == 'bag' and unit_size and unit_size > 0:
            quantity_kg = await self._convert_to_kg(product_id, 0, unit_size, unit_size_type)
        # Nếu chuyển bằng chai/lọ (medication) và có unit_size, tính quantity từ unit_size
        elif unit_size_type == 'package' and unit_size and unit_size > 0:
            quantity_kg = await self._convert_to_base_unit(product_id, 0, unit_size, unit_size_type)
        else:
            quantity_kg = await self._convert_to_kg(
                product_id, abs(data.get("quantity") or 0), unit_size or abs(data.get("quantity") or 0), unit_size_type
            )

        # Check source stock (read-only, before transaction)
        current = await db.fetchval(
            "SELECT quantity FROM inventory WHERE warehouse_id = $1 AND product_id = $2",
            data["from_warehouse_id"], data["product_id"],
        )
        # Lấy tên đơn vị thực của product để hiển thị đúng trong error
        product_unit = await db.fetchval(
            "SELECT unit FROM products WHERE id = $1", product_id
        ) or "đơn vị"
        if current is None or current < quantity_kg:
            return {"ok": False, "message": f"Không đủ tồn kho nguồn (hiện có: {current or 0} {product_unit})"}

        # ── Atomic transaction: 4 writes commit together or rollback together ──
        async with db.transaction() as conn:
            # 1. Insert export transaction at source
            await conn.execute(
                """INSERT INTO inventory_transactions
                (warehouse_id, product_id, transaction_type, quantity,
                 reference_type, from_warehouse_id, to_warehouse_id, notes, created_by, unit_size, unit_size_type)
                VALUES ($1, $2, 'export', $3, 'transfer', $4, $5, $6, $7, $8, $9)""",
                data["from_warehouse_id"], data["product_id"], -quantity_kg,
                data["from_warehouse_id"], data["to_warehouse_id"],
                data.get("notes"), data.get("created_by"),
                str(unit_size) if unit_size is not None else None, unit_size_type,
            )
            # 2. Decrement source inventory
            await conn.execute(
                "UPDATE inventory SET quantity = quantity - $3, updated_at = NOW() WHERE warehouse_id = $1 AND product_id = $2",
                data["from_warehouse_id"], data["product_id"], quantity_kg,
            )
            # 3. Insert import transaction at destination
            await conn.execute(
                """INSERT INTO inventory_transactions
                (warehouse_id, product_id, transaction_type, quantity,
                 reference_type, from_warehouse_id, to_warehouse_id, notes, created_by, unit_size, unit_size_type)
                VALUES ($1, $2, 'import', $3, 'transfer', $4, $5, $6, $7, $8, $9)""",
                data["to_warehouse_id"], data["product_id"], quantity_kg,
                data["from_warehouse_id"], data["to_warehouse_id"],
                data.get("notes"), data.get("created_by"),
                str(unit_size) if unit_size is not None else None, unit_size_type,
            )
            # 4. Upsert destination inventory
            await conn.execute(
                """INSERT INTO inventory (warehouse_id, product_id, quantity, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (warehouse_id, product_id)
                DO UPDATE SET quantity = inventory.quantity + $3, updated_at = NOW()""",
                data["to_warehouse_id"], data["product_id"], quantity_kg,
            )

        # Queue sync to cloud (after transaction committed; queue is its own safety net)
        export_payload = {
            "warehouse_id": data["from_warehouse_id"],
            "product_id": data["product_id"],
            "transaction_type": "export",
            "quantity": -quantity_kg,
            "unit_size": unit_size,
            "unit_size_type": unit_size_type,
            "reference_type": "transfer",
            "from_warehouse_id": data["from_warehouse_id"],
            "to_warehouse_id": data["to_warehouse_id"],
            "notes": data.get("notes"),
        }
        import_payload = {
            "warehouse_id": data["to_warehouse_id"],
            "product_id": data["product_id"],
            "transaction_type": "import",
            "quantity": quantity_kg,
            "unit_size": unit_size,
            "unit_size_type": unit_size_type,
            "reference_type": "transfer",
            "from_warehouse_id": data["from_warehouse_id"],
            "to_warehouse_id": data["to_warehouse_id"],
            "notes": data.get("notes"),
        }
        await sync_service.queue_change("inventory_transactions", f"transfer-{data['from_warehouse_id']}-{data['product_id']}-{-quantity_kg}", "export", export_payload)
        await sync_service.queue_change("inventory_transactions", f"transfer-{data['to_warehouse_id']}-{data['product_id']}-{quantity_kg}", "import", import_payload)

        return {"ok": True, "transferred": quantity_kg, "bags": unit_size if unit_size_type == 'bag' else None}

    # ── Transaction History ───────────────────────────

    async def get_transactions(self, warehouse_id: int = None,
                               product_id: int = None,
                               limit: int = 50) -> list[dict]:
        conditions = []
        params = []
        idx = 1

        if warehouse_id:
            # Chỉ trả transactions được GHI NHẬN tại kho này.
            # Transfer có 2 record (export ở nguồn, import ở đích) — mỗi record
            # hiển thị ở đúng kho của nó, không dedupe ở server.
            conditions.append(f"t.warehouse_id = ${idx}")
            params.append(warehouse_id)
            idx += 1
        if product_id:
            conditions.append(f"t.product_id = ${idx}")
            params.append(product_id)
            idx += 1

        where = f"WHERE {' AND '.join(conditions)}" if conditions else ""
        params.append(limit)

        rows = await db.fetch(
            f"""SELECT t.*, p.name as product_name, p.unit,
                       w.name as warehouse_name,
                       fw.name as from_warehouse_name,
                       tw.name as to_warehouse_name
            FROM inventory_transactions t
            JOIN products p ON t.product_id = p.id
            JOIN warehouses w ON t.warehouse_id = w.id
            LEFT JOIN warehouses fw ON t.from_warehouse_id = fw.id
            LEFT JOIN warehouses tw ON t.to_warehouse_id = tw.id
            {where}
            ORDER BY t.created_at DESC LIMIT ${idx}""",
            *params,
        )
        return [dict(r) for r in rows]

    # ── Reversal (đối ứng giao dịch) ────────────────────────────────────

    async def reverse_transaction(self, txn_id: int, created_by: str = None) -> dict:
        """Hủy một giao dịch nhập/xuất bằng dòng ĐỐI ỨNG — không xóa cứng.

        Dòng mới giữ nguyên transaction_type, quantity = -qty (UPSERT inventory
        `+= quantity` tự đúng chiều cả hai), unit_price/total_price đảo dấu nếu có
        (để resolve_prices bỏ nó — chỉ nhìn unit_price > 0),
        reference_type='reversal', reference_id = id dòng cũ.
        Guard: hoàn tác làm tồn âm → 409. Chuyển kho (2 dòng paired) → 400, giai đoạn 3.
        Trả {ok, status?, message?} — route đổi status thành HTTPException."""
        txn = await db.fetchrow(
            "SELECT * FROM inventory_transactions WHERE id = $1", txn_id)
        if not txn:
            return {"ok": False, "status": 404, "message": "Không tìm thấy giao dịch"}
        if (txn["transaction_type"] not in ("import", "export")
                or txn["reference_type"] == "transfer"
                or txn["from_warehouse_id"] or txn["to_warehouse_id"]):
            return {"ok": False, "status": 400,
                    "message": "Chỉ hoàn tác được dòng nhập/xuất thường. "
                               "Chuyển kho gồm 2 dòng paired — sẽ hỗ trợ ở giai đoạn 3."}
        if txn["reference_type"] == "reversal":
            return {"ok": False, "status": 400,
                    "message": "Dòng đối ứng không thể hoàn tác tiếp"}
        async with db.transaction() as conn:
            already = await conn.fetchval(
                """SELECT 1 FROM inventory_transactions
                WHERE reference_type = 'reversal' AND reference_id = $1 LIMIT 1""",
                txn_id)
            if already:
                return {"ok": False, "status": 409,
                        "message": "Giao dịch đã bị đối ứng trước đó"}
            qty = float(txn["quantity"] or 0)
            current = await conn.fetchval(
                """SELECT quantity FROM inventory
                WHERE warehouse_id = $1 AND product_id = $2 FOR UPDATE""",
                txn["warehouse_id"], txn["product_id"])
            if float(current or 0) - qty < 0:
                return {"ok": False, "status": 409,
                        "message": f"Hoàn tác sẽ làm tồn âm "
                                   f"({float(current or 0):.1f} − {abs(qty):.1f})"}
            row = await conn.fetchrow(
                """INSERT INTO inventory_transactions
                (warehouse_id, product_id, transaction_type, quantity,
                 reference_type, reference_id, supplier, unit_price, batch_number,
                 expiry_date, notes, created_by, unit, unit_size, unit_size_type,
                 total_price, export_type)
                VALUES ($1, $2, $3, $4, 'reversal', $5, $6, $7, $8, $9, $10, $11,
                        $12, $13, $14, $15, $16)
                RETURNING id""",
                txn["warehouse_id"], txn["product_id"], txn["transaction_type"], -qty,
                txn_id, txn["supplier"],
                -float(txn["unit_price"]) if txn["unit_price"] is not None else None,
                txn["batch_number"], txn["expiry_date"],
                f"Đối ứng #{txn_id}", created_by,
                txn["unit"], txn["unit_size"], txn["unit_size_type"],
                -float(txn["total_price"]) if txn["total_price"] is not None else None,
                txn["export_type"],
            )
            await conn.execute(
                """INSERT INTO inventory (warehouse_id, product_id, quantity, updated_at)
                VALUES ($1, $2, $3, NOW())
                ON CONFLICT (warehouse_id, product_id)
                DO UPDATE SET quantity = inventory.quantity + $3, updated_at = NOW()""",
                txn["warehouse_id"], txn["product_id"], -qty,
            )
        await sync_service.queue_change(
            "inventory_transactions", f"{txn['warehouse_id']}-{txn['product_id']}-{-qty}",
            "import" if qty < 0 else "export",
            {"reversal_of": txn_id, "quantity": -qty})
        return {"ok": True, "reversal_id": row["id"], "quantity_delta": -qty}

    # ── Barn Default Warehouses ─────────────────────────────────────────

    async def set_default_warehouse(self, barn_id: str, warehouse_type: str, warehouse_id: int) -> dict:
        """Set the default warehouse for a barn + warehouse_type combination.

        Business rules:
        - warehouse_type must be 'feed' or 'medication'
        - warehouse must be active
        - warehouse_type must match the warehouse's warehouse_type
        """
        if warehouse_type not in ("feed", "medication"):
            return {"ok": False, "message": "warehouse_type must be 'feed' or 'medication'"}

        # Validate warehouse exists and is active
        warehouse = await self.get_warehouse(warehouse_id)
        if not warehouse:
            return {"ok": False, "message": "Warehouse not found"}
        if not warehouse.get("active"):
            return {"ok": False, "message": "Warehouse is not active"}
        if warehouse.get("warehouse_type") not in (warehouse_type, "mixed"):
            return {"ok": False, "message": f"Warehouse type '{warehouse['warehouse_type']}' does not match '{warehouse_type}'"}

        # Validate barn exists
        barn = await db.fetchval("SELECT 1 FROM barns WHERE id = $1", barn_id)
        if not barn:
            return {"ok": False, "message": "Barn not found"}

        row = await db.fetchrow(
            """INSERT INTO barn_default_warehouses (barn_id, warehouse_type, warehouse_id)
            VALUES ($1, $2, $3)
            ON CONFLICT (barn_id, warehouse_type) DO UPDATE SET
                warehouse_id = $3, updated_at = NOW()
            RETURNING *""",
            barn_id, warehouse_type, warehouse_id,
        )
        return {"ok": True, "default_warehouse": dict(row)}

    async def get_default_warehouse(self, barn_id: str, warehouse_type: str) -> Optional[dict]:
        """Get the default warehouse for a barn + warehouse_type."""
        row = await db.fetchrow(
            """SELECT bdw.*, w.name as warehouse_name, w.warehouse_type, w.code as warehouse_code
            FROM barn_default_warehouses bdw
            JOIN warehouses w ON bdw.warehouse_id = w.id
            WHERE bdw.barn_id = $1 AND bdw.warehouse_type = $2""",
            barn_id, warehouse_type,
        )
        return dict(row) if row else None

    async def list_default_warehouses(self, barn_id: str = None) -> list[dict]:
        """List all barn default warehouse assignments."""
        query = """
            SELECT bdw.*, w.name as warehouse_name, w.warehouse_type,
                   w.code as warehouse_code, b.name as barn_name
            FROM barn_default_warehouses bdw
            JOIN warehouses w ON bdw.warehouse_id = w.id
            JOIN barns b ON bdw.barn_id = b.id
        """
        params = []
        if barn_id:
            query += " WHERE bdw.barn_id = $1"
            params.append(barn_id)
        query += " ORDER BY bdw.barn_id, bdw.warehouse_type"

        rows = await db.fetch(query, *params)
        return [dict(r) for r in rows]

    async def delete_default_warehouse(self, barn_id: str, warehouse_type: str) -> dict:
        """Remove a default warehouse assignment."""
        await db.execute(
            "DELETE FROM barn_default_warehouses WHERE barn_id = $1 AND warehouse_type = $2",
            barn_id, warehouse_type,
        )
        return {"ok": True, "message": "Default warehouse removed"}

    # ── Inventory Alerts ────────────────────────────────────────────────

    async def check_low_stock_alerts(self, warehouse_id: int = None, barn_id: str = None) -> list[dict]:
        """Check inventory against min_stock_alert threshold and create/update alerts.

        Uses inventory_alert_rules for threshold overrides when available.
        Returns list of affected inventory items with their alert status.
        """
        # Build query to get inventory with rule overrides
        conditions = ["i.quantity > 0"]
        params = []
        idx = 1

        if warehouse_id:
            conditions.append(f"i.warehouse_id = ${idx}")
            params.append(warehouse_id)
            idx += 1

        # Get inventory items that may need alerts
        # Include items where quantity <= product.min_stock_alert OR quantity <= rule.threshold
        rows = await db.fetch(
            f"""SELECT DISTINCT ON (i.id)
                      i.id as inventory_id, i.warehouse_id, i.product_id,
                      i.quantity,
                      p.name as product_name, p.min_stock_alert, p.unit,
                      w.name as warehouse_name, w.warehouse_type, w.barn_id,
                      r.threshold as rule_threshold,
                      r.severity as rule_severity,
                      r.enabled as rule_enabled,
                      r.frequency_minutes
               FROM inventory i
               JOIN products p ON i.product_id = p.id
               JOIN warehouses w ON i.warehouse_id = w.id
               LEFT JOIN inventory_alert_rules r ON
                   (r.warehouse_id = i.warehouse_id OR r.warehouse_id IS NULL)
                   AND (r.product_id = i.product_id OR r.product_id IS NULL)
                   AND r.alert_type = 'low_stock'
                   AND r.enabled = TRUE
               WHERE ({' AND '.join(conditions)})
                 AND (
                     -- Check against rule threshold if exists
                     (r.threshold IS NOT NULL AND i.quantity <= r.threshold)
                     -- OR check against product min_stock_alert
                     OR (r.threshold IS NULL AND p.min_stock_alert > 0 AND i.quantity <= p.min_stock_alert)
                 )
               ORDER BY i.id""",
            *params,
        )

        triggered_alerts = []
        for row in rows:
            inventory_id = row["inventory_id"]
            current_qty = float(row["quantity"] or 0)

            # Use rule threshold if available, otherwise product min_stock_alert
            rule_threshold = row.get("rule_threshold")
            threshold = float(rule_threshold if rule_threshold is not None else (row["min_stock_alert"] or 0))

            if threshold <= 0:
                continue  # No threshold configured, skip

            # Use rule severity if available, otherwise calculate
            rule_severity = row.get("rule_severity")

            if current_qty == 0:
                severity = rule_severity or "critical"
                alert_type = "out_of_stock"
            elif current_qty <= threshold * 0.5:
                severity = rule_severity or "critical"
                alert_type = "low_stock"
            elif current_qty <= threshold:
                severity = rule_severity or "warning"
                alert_type = "low_stock"
            else:
                severity = "info"
                alert_type = "low_stock"

            # Upsert alert (only if not soft-deleted)
            message = f"{row['product_name']} in {row['warehouse_name']}: {current_qty} {row.get('unit', 'units')} remaining (threshold: {threshold})"

            alert_row = await db.fetchrow(
                """INSERT INTO inventory_alerts
                (warehouse_id, product_id, alert_type, severity, message,
                 current_quantity, threshold_value, acknowledged)
                VALUES ($1, $2, $3, $4, $5, $6, $7, FALSE)
                ON CONFLICT (warehouse_id, product_id) DO UPDATE SET
                    alert_type = $3, severity = $4, message = $5,
                    current_quantity = $6, threshold_value = $7,
                    acknowledged = FALSE, resolved_at = NULL, deleted_at = NULL, is_enabled = TRUE
                RETURNING *""",
                row["warehouse_id"], row["product_id"],
                alert_type, severity, message, current_qty, threshold,
            )
            triggered_alerts.append({
                "id": alert_row["id"],
                "inventory_id": inventory_id,
                "warehouse_id": row["warehouse_id"],
                "product_id": row["product_id"],
                "product_name": row["product_name"],
                "warehouse_name": row["warehouse_name"],
                "quantity": current_qty,
                "threshold": threshold,
                "alert_type": alert_type,
                "severity": severity,
                "rule_threshold": rule_threshold,
            })

        return triggered_alerts

    async def get_active_alerts(self, warehouse_id: int = None,
                                alert_type: str = None,
                                unacknowledged_only: bool = True) -> list[dict]:
        """Get current inventory alerts."""
        conditions = ["1=1"]
        params = []
        idx = 1

        if warehouse_id:
            conditions.append(f"ia.warehouse_id = ${idx}")
            params.append(warehouse_id)
            idx += 1
        if alert_type:
            conditions.append(f"ia.alert_type = ${idx}")
            params.append(alert_type)
            idx += 1
        if unacknowledged_only:
            conditions.append("ia.acknowledged = FALSE")

        where = f"WHERE {' AND '.join(conditions)}"
        rows = await db.fetch(
            f"""SELECT ia.*, p.name as product_name, w.name as warehouse_name,
                       w.warehouse_type, w.code as warehouse_code
                FROM inventory_alerts ia
                JOIN products p ON ia.product_id = p.id
                JOIN warehouses w ON ia.warehouse_id = w.id
                {where}
                ORDER BY
                    CASE ia.severity
                        WHEN 'critical' THEN 1
                        WHEN 'warning' THEN 2
                        ELSE 3
                    END,
                    ia.created_at DESC""",
            *params,
        )
        return [dict(r) for r in rows]

    async def acknowledge_alert(self, alert_id: int, acknowledged_by: str = None) -> dict:
        """Acknowledge an inventory alert."""
        row = await db.fetchrow(
            """UPDATE inventory_alerts
            SET acknowledged = TRUE, acknowledged_by = $1, acknowledged_at = NOW()
            WHERE id = $2 RETURNING *""",
            acknowledged_by, alert_id,
        )
        if not row:
            return {"ok": False, "message": "Alert not found"}
        return {"ok": True, "alert": dict(row)}

    async def resolve_alert(self, alert_id: int) -> dict:
        """Mark an alert as resolved (acknowledged + resolved_at set)."""
        row = await db.fetchrow(
            """UPDATE inventory_alerts
            SET acknowledged = TRUE, resolved_at = NOW()
            WHERE id = $1 RETURNING *""",
            alert_id,
        )
        if not row:
            return {"ok": False, "message": "Alert not found"}
        return {"ok": True, "alert": dict(row)}

    async def delete_alert(self, alert_id: int) -> dict:
        """Soft-delete an alert (set deleted_at)."""
        row = await db.fetchrow(
            """UPDATE inventory_alerts
            SET deleted_at = NOW(), is_enabled = FALSE
            WHERE id = $1 RETURNING *""",
            alert_id,
        )
        if not row:
            return {"ok": False, "message": "Alert not found"}
        return {"ok": True, "alert": dict(row)}

    # ── Inventory Alert Rules ─────────────────────────────────────────

    async def list_alert_rules(self, warehouse_id: int = None,
                               product_id: int = None,
                               barn_id: str = None,
                               enabled: bool = None) -> list[dict]:
        """List inventory alert rules with optional filters."""
        conditions = ["1=1"]
        params = []
        idx = 1

        if warehouse_id is not None:
            conditions.append(f"(warehouse_id = ${idx} OR warehouse_id IS NULL)")
            params.append(warehouse_id)
            idx += 1
        if product_id is not None:
            conditions.append(f"(product_id = ${idx} OR product_id IS NULL)")
            params.append(product_id)
            idx += 1
        if barn_id is not None:
            conditions.append(f"(barn_id = ${idx} OR barn_id IS NULL)")
            params.append(barn_id)
            idx += 1
        if enabled is not None:
            conditions.append(f"enabled = ${idx}")
            params.append(enabled)
            idx += 1

        where = f"WHERE {' AND '.join(conditions)}"
        rows = await db.fetch(
            f"""SELECT r.*,
                       w.name as warehouse_name, w.code as warehouse_code,
                       p.name as product_name, p.code as product_code,
                       b.name as barn_name
                FROM inventory_alert_rules r
                LEFT JOIN warehouses w ON r.warehouse_id = w.id
                LEFT JOIN products p ON r.product_id = p.id
                LEFT JOIN barns b ON r.barn_id = b.id
                {where}
                ORDER BY r.enabled DESC, r.alert_type, r.created_at DESC""",
            *params,
        )
        return [dict(r) for r in rows]

    async def get_alert_rule(self, rule_id: int) -> Optional[dict]:
        """Get a single alert rule by ID."""
        row = await db.fetchrow(
            """SELECT r.*,
                      w.name as warehouse_name,
                      p.name as product_name,
                      b.name as barn_name
               FROM inventory_alert_rules r
               LEFT JOIN warehouses w ON r.warehouse_id = w.id
               LEFT JOIN products p ON r.product_id = p.id
               LEFT JOIN barns b ON r.barn_id = b.id
               WHERE r.id = $1""",
            rule_id,
        )
        return dict(row) if row else None

    async def create_alert_rule(self, data: dict) -> dict:
        """Create an inventory alert rule.

        Business rules:
        - warehouse_id and product_id are REQUIRED
        - warehouse_id + product_id + alert_type must be unique
        - threshold can be null (will use product.min_stock_alert)
        """
        # Validate warehouse_id is required
        if not data.get("warehouse_id"):
            return {"ok": False, "message": "Warehouse is required"}

        # Validate product_id is required
        if not data.get("product_id"):
            return {"ok": False, "message": "Product is required"}

        # Validate warehouse exists
        wh = await db.fetchrow("SELECT id FROM warehouses WHERE id = $1", data["warehouse_id"])
        if not wh:
            return {"ok": False, "message": "Warehouse not found"}

        # Validate product exists
        prod = await db.fetchrow("SELECT id FROM products WHERE id = $1", data["product_id"])
        if not prod:
            return {"ok": False, "message": "Product not found"}

        try:
            row = await db.fetchrow(
                """INSERT INTO inventory_alert_rules
                (warehouse_id, product_id, alert_type, threshold, frequency_minutes, enabled, severity, barn_id, note)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9)
                RETURNING *""",
                data.get("warehouse_id"),
                data.get("product_id"),
                data.get("alert_type", "low_stock"),
                data.get("threshold"),
                data.get("frequency_minutes", 60),
                data.get("enabled", True),
                data.get("severity", "warning"),
                data.get("barn_id"),
                data.get("note"),
            )
            return {"ok": True, "rule": dict(row)}
        except Exception as e:
            if "unique" in str(e).lower():
                return {"ok": False, "message": "Rule already exists for this warehouse+product+alert_type combination"}
            return {"ok": False, "message": str(e)}

    async def update_alert_rule(self, rule_id: int, data: dict) -> dict:
        """Update an inventory alert rule."""
        # Get existing rule
        existing = await db.fetchrow("SELECT * FROM inventory_alert_rules WHERE id = $1", rule_id)
        if not existing:
            return {"ok": False, "message": "Rule not found"}

        # Validate warehouse_id cannot be null/empty if provided
        if "warehouse_id" in data and (data["warehouse_id"] is None or data["warehouse_id"] == ""):
            return {"ok": False, "message": "Warehouse cannot be empty"}

        # Validate product_id cannot be null/empty if provided
        if "product_id" in data and (data["product_id"] is None or data["product_id"] == ""):
            return {"ok": False, "message": "Product cannot be empty"}

        # Validate warehouse exists if changing
        if "warehouse_id" in data and data["warehouse_id"]:
            wh = await db.fetchrow("SELECT id FROM warehouses WHERE id = $1", data["warehouse_id"])
            if not wh:
                return {"ok": False, "message": "Warehouse not found"}

        # Validate product exists if changing
        if "product_id" in data and data["product_id"]:
            prod = await db.fetchrow("SELECT id FROM products WHERE id = $1", data["product_id"])
            if not prod:
                return {"ok": False, "message": "Product not found"}

        # Build update query dynamically
        update_fields = []
        params = []
        idx = 1

        for field in ["warehouse_id", "product_id", "alert_type", "threshold",
                      "frequency_minutes", "enabled", "severity", "barn_id", "note"]:
            if field in data:
                update_fields.append(f"{field} = ${idx}")
                params.append(data[field])
                idx += 1

        if not update_fields:
            return {"ok": False, "message": "No fields to update"}

        update_fields.append(f"updated_at = NOW()")
        params.append(rule_id)

        query = f"""UPDATE inventory_alert_rules
                    SET {', '.join(update_fields)}
                    WHERE id = ${idx}
                    RETURNING *"""

        try:
            row = await db.fetchrow(query, *params)
            return {"ok": True, "rule": dict(row)}
        except Exception as e:
            if "unique" in str(e).lower():
                return {"ok": False, "message": "Rule already exists for this warehouse+product+alert_type combination"}
            return {"ok": False, "message": str(e)}

    async def delete_alert_rule(self, rule_id: int) -> dict:
        """Delete an inventory alert rule."""
        row = await db.fetchrow(
            "DELETE FROM inventory_alert_rules WHERE id = $1 RETURNING id",
            rule_id,
        )
        if not row:
            return {"ok": False, "message": "Rule not found"}
        return {"ok": True, "message": "Rule deleted"}

    async def toggle_alert_rule(self, rule_id: int, enabled: bool) -> dict:
        """Enable or disable an alert rule."""
        row = await db.fetchrow(
            """UPDATE inventory_alert_rules
            SET enabled = $1, updated_at = NOW()
            WHERE id = $2 RETURNING *""",
            enabled, rule_id,
        )
        if not row:
            return {"ok": False, "message": "Rule not found"}
        return {"ok": True, "rule": dict(row)}

    # ── Stocktake (Kiểm kê cuối đàn) ────────────────────────────────────

    async def stocktake_adjust(self, data: dict, created_by: str = None) -> dict:
        """Ghi sổ kiểm kê: chênh lệch sổ-sách-vs-thực = dòng import/export.

        Diff dương (thực > sổ) → dòng import; diff âm → dòng export. Mọi dòng
        mang reference_type='stocktake', reference_id=cycle_id để sổ cái và
        cờ bất thường nhận diện. Dùng db.transaction + FOR UPDATE để đọc sổ
        và ghi khớp nhau atomic. Trả {ok, adjusted, rows}.
        """
        warehouse_id = data["warehouse_id"]
        cycle_id = data.get("cycle_id")
        reason = data.get("reason")
        items = data.get("items") or []

        async with db.transaction() as conn:
            rows_book = await conn.fetch(
                """SELECT product_id, quantity FROM inventory
                WHERE warehouse_id = $1 FOR UPDATE""", warehouse_id)
            book_map = {r["product_id"]: float(r["quantity"] or 0) for r in rows_book}
            try:
                diffs = build_stocktake_rows(book_map, items, reason=reason)
            except ValueError as exc:
                return {"ok": False, "status": 400, "message": str(exc)}
            for d in diffs:
                await conn.execute(
                    """INSERT INTO inventory_transactions
                    (warehouse_id, product_id, transaction_type, quantity,
                     reference_type, reference_id, notes, created_by, unit)
                    VALUES ($1, $2, $3, $4, 'stocktake', $5, $6, $7, 'kg')""",
                    warehouse_id, d["product_id"], d["transaction_type"],
                    d["quantity"], cycle_id, d["notes"], created_by,
                )
                await conn.execute(
                    """INSERT INTO inventory (warehouse_id, product_id, quantity, updated_at)
                    VALUES ($1, $2, $3, NOW())
                    ON CONFLICT (warehouse_id, product_id)
                    DO UPDATE SET quantity = inventory.quantity + $3, updated_at = NOW()""",
                    warehouse_id, d["product_id"], d["quantity"],
                )
        for d in diffs:
            await sync_service.queue_change(
                "inventory_transactions",
                f"{warehouse_id}-{d['product_id']}-{d['quantity']}",
                d["transaction_type"],
                {"stocktake_of": cycle_id, "quantity": d["quantity"],
                 "book": d["book"], "physical": d["physical"]})
        return {"ok": True, "adjusted": len(diffs), "rows": diffs}


def build_stocktake_rows(book_map: dict, items: list, reason: str = None) -> list:
    """Pure: so sổ sách (book_map: product_id→kg) với số thực kiểm kê (items).

    Mỗi item {product_id, physical_kg}. Bỏ qua diff==0. Trả list diff:
    {product_id, book, physical, quantity (signed), transaction_type, notes}.
    Validation (ValueError): physical < 0, product không có trong kho (book_map).
    physical==0 khi sổ âm → diff dương (import bù).
    """
    rows = []
    for it in items:
        pid = it["product_id"]
        physical = float(it["physical_kg"])
        if physical < 0:
            raise ValueError(f"Số thực kiểm kê không thể âm (sp {pid}: {physical:g})")
        if pid not in book_map:
            raise ValueError(f"Sản phẩm {pid} không có trong kho này")
        book = float(book_map[pid])
        diff = physical - book
        if abs(diff) < 1e-9:
            continue
        notes = f"Kiểm kê: sổ {book:g} → thực {physical:g}"
        if reason:
            notes += f" — {reason}"
        rows.append({
            "product_id": pid,
            "book": book,
            "physical": physical,
            "quantity": diff,
            "transaction_type": "import" if diff > 0 else "export",
            "notes": notes,
        })
    return rows


inventory_service = InventoryService()
