"""Tiny FastAPI service used to demo the agent end to end."""
from typing import Dict, List, Optional

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel, Field

app = FastAPI(title="Sample Items API", version="1.0.0")


class Item(BaseModel):
    id: int
    name: str = Field(min_length=1, max_length=50)
    price: float = Field(ge=0)
    tags: List[str] = []


class ItemCreate(BaseModel):
    name: str = Field(min_length=1, max_length=50)
    price: float = Field(ge=0)
    tags: List[str] = []


_DB: Dict[int, Item] = {}


@app.get("/items", response_model=List[Item])
def list_items(tag: Optional[str] = None) -> List[Item]:
    items = list(_DB.values())
    if tag:
        items = [i for i in items if tag in i.tags]
    return items


@app.post("/items", response_model=Item, status_code=201)
def create_item(payload: ItemCreate) -> Item:
    new_id = max(_DB, default=0) + 1
    item = Item(id=new_id, **payload.model_dump())
    _DB[new_id] = item
    return item


@app.get("/items/{item_id}", response_model=Item)
def get_item(item_id: int) -> Item:
    if item_id not in _DB:
        raise HTTPException(status_code=404, detail="item not found")
    return _DB[item_id]


@app.delete("/items/{item_id}", status_code=204)
def delete_item(item_id: int) -> None:
    if item_id not in _DB:
        raise HTTPException(status_code=404, detail="item not found")
    del _DB[item_id]
