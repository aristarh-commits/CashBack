// Единый SVG-иконочный сет (фаза 27): kebab-имя → Lucide-компонент.
// Заменяет emoji прототипа. Имена MCC-иконок приходят с бэкенда (фаза 21).
import type { CSSProperties } from "react";
import {
  ShoppingCart, Pill, Fuel, Utensils, Store, Hotel, Bus, Laptop, Shirt,
  Clapperboard, Hammer, Sparkles, Sandwich, BookOpen, Megaphone, Users, Banknote, Target,
  CircleCheck, CreditCard, Wallet, Trophy, TrendingUp, TriangleAlert,
  ShieldCheck, ChartColumn, Zap, Hourglass, Rocket, Tag, Inbox, Smartphone,
  ShoppingBasket, Croissant, CarTaxiFront, Baby, Refrigerator, Sofa, Package, Phone, HousePlug,
  ArrowLeftRight, PawPrint, ToyBrick, Gift, Palette, Camera, Scissors, WashingMachine, Wrench,
  Car, Plane, Stethoscope, Smile, Hospital, HeartPulse, GraduationCap, Briefcase,
  HeartHandshake, Gem,
  type LucideIcon,
} from "lucide-react";

const REGISTRY: Record<string, LucideIcon> = {
  // MCC-категории (имена из reference_data.py)
  "shopping-cart": ShoppingCart, "pill": Pill, "fuel": Fuel, "utensils": Utensils,
  "store": Store, "hotel": Hotel, "bus": Bus, "laptop": Laptop, "shirt": Shirt,
  "clapperboard": Clapperboard, "hammer": Hammer, "sparkles": Sparkles,
  "sandwich": Sandwich, "book-open": BookOpen,
  "shopping-basket": ShoppingBasket, "croissant": Croissant, "car-taxi-front": CarTaxiFront,
  "baby": Baby, "refrigerator": Refrigerator, "sofa": Sofa, "package": Package, "phone": Phone,
  "house-plug": HousePlug, "arrow-left-right": ArrowLeftRight, "paw-print": PawPrint,
  "toy-brick": ToyBrick, "gift": Gift, "palette": Palette, "camera": Camera,
  "scissors": Scissors, "washing-machine": WashingMachine, "wrench": Wrench, "car": Car,
  "plane": Plane, "stethoscope": Stethoscope, "smile": Smile, "hospital": Hospital,
  "heart-pulse": HeartPulse, "graduation-cap": GraduationCap, "briefcase": Briefcase,
  "heart-handshake": HeartHandshake, "gem": Gem,
  // KPI / инсайты / интро
  "megaphone": Megaphone, "users": Users, "banknote": Banknote, "target": Target,
  "circle-check": CircleCheck, "credit-card": CreditCard, "wallet": Wallet,
  "trophy": Trophy, "trending-up": TrendingUp, "triangle-alert": TriangleAlert,
  "shield-check": ShieldCheck, "chart-column": ChartColumn, "zap": Zap,
  "hourglass": Hourglass, "rocket": Rocket, "inbox": Inbox,
  "smartphone": Smartphone,
};

interface IconProps {
  name?: string;
  size?: number;
  color?: string;
  strokeWidth?: number;
  style?: CSSProperties;
}

/** Неизвестное имя — нейтральный ярлык, а не пустое место. */
export function Icon({ name = "", size = 18, color = "currentColor", strokeWidth = 1.7, style }: IconProps) {
  const Cmp = REGISTRY[name] || Tag;
  return <Cmp size={size} color={color} strokeWidth={strokeWidth} style={style} />;
}

export default Icon;
