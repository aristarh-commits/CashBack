import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { getCategories, setCategoryExcluded, type Category } from "./api";
import type { TabProps } from "./Home";
import { CategoryMark, Failure, Skeleton } from "./ui";

export function Categories({ session, notify }: TabProps) {
  const queryClient = useQueryClient();
  const key = ["categories", session.userId];
  const categories = useQuery({ queryKey: key, queryFn: () => getCategories(session) });

  const toggle = useMutation({
    mutationFn: ({ category, excluded }: { category: Category; excluded: boolean }) =>
      setCategoryExcluded(session, category.mcc_code, excluded),
    // Переключатель сдвигается сразу; не сохранилось — вернётся на место.
    onMutate: ({ category, excluded }) => {
      const set = (value: boolean) => queryClient.setQueryData<Category[]>(key, list =>
        list?.map(c => (c.mcc_code === category.mcc_code ? { ...c, excluded: value } : c)));
      set(excluded);
      return () => set(!excluded);
    },
    onError: (_error, { category }, undo) => {
      undo?.();
      notify(`Не удалось изменить категорию «${category.category_name}». Попробуйте ещё раз.`, true);
    },
    onSuccess: (_data, { excluded }) => {
      queryClient.invalidateQueries({ queryKey: ["offers", session.userId] });
      // Вернули категорию — для неё могут найтись новые предложения.
      if (!excluded) queryClient.invalidateQueries({ queryKey: ["picked", session.userId] });
    },
  });

  return (
    <section>
      <h2>О чём предлагать</h2>
      <p className="lead">
        Выключите категории, которые вам не интересны. Уже принятые предложения останутся в силе.
      </p>
      {categories.isPending && <Skeleton rows={6} />}
      {categories.isError && (
        <Failure text="Не удалось загрузить категории." onRetry={() => categories.refetch()} />
      )}
      {categories.data && (
        <ul className="rows switches">
          {categories.data.map(c => (
            <li key={c.mcc_code}>
              <label>
                <CategoryMark mcc={c.mcc_code} />
                <span>{c.category_name}</span>
                <input type="checkbox" role="switch" checked={!c.excluded}
                       onChange={e => toggle.mutate({ category: c, excluded: !e.target.checked })} />
              </label>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}
