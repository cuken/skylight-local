"""
Starter recipes for a new household's Recipe Box.

Upstream ships every household with a Recipe Box that already has a few
recipes in it; an empty one makes Meals and Recipes look broken-but-working.
Same reasoning as the default lists and meal categories in `seed.py`.

These are simple, original placeholder recipes written for this project. Edit
or delete them freely from the web app or the frame; re-seeding only ever adds
a recipe whose summary is missing, so your changes are never overwritten.

Note the `Ingredients:` / `Instructions:` shape. That convention is exactly
what `meals.recipe_ingredients()` parses, which is why `add_to_grocery_list`
works out of the box for these and not for free-form prose. Three of them --
Leftovers, Takeout, Eat Out -- have no ingredients and yield nothing by design.
"""
from __future__ import annotations

#: (summary, meal category label, description). Category labels match
#: `seed.DEFAULT_MEAL_CATEGORIES`; a recipe whose category is missing is
#: attached to none rather than guessed at.
DEFAULT_RECIPES: list[dict] = [{'summary': 'Milk & Cereal',
  'category': 'Breakfast',
  'description': 'Ingredients:\n'
                 '- Your favorite cereal\n'
                 '- Milk\n'
                 '- Banana or berries (optional)\n'
                 '\n'
                 'Instructions:\n'
                 '1. Fill a bowl about two-thirds full with cereal.\n'
                 '2. Add milk to taste.\n'
                 '3. Top with sliced banana or berries if you have them.\n'},
 {'summary': 'Eggs',
  'category': 'Breakfast',
  'description': 'Ingredients:\n'
                 '- Eggs\n'
                 '- Butter\n'
                 '- Salt\n'
                 '- Pepper\n'
                 '- Shredded cheese (optional)\n'
                 '\n'
                 'Instructions:\n'
                 '1. Beat the eggs in a bowl with a pinch of salt.\n'
                 '2. Melt a little butter in a pan on medium-low.\n'
                 '3. Add the eggs and fold slowly with a spatula until just set.\n'
                 '4. Sprinkle with cheese and pepper and serve right away.\n'},
 {'summary': 'Pancakes',
  'category': 'Breakfast',
  'description': 'Ingredients:\n'
                 '- 1 1/2 cups flour\n'
                 '- 1 tbsp sugar\n'
                 '- 2 tsp baking powder\n'
                 '- 1/2 tsp salt\n'
                 '- 1 1/4 cups milk\n'
                 '- 1 egg\n'
                 '- 3 tbsp melted butter\n'
                 '\n'
                 'Instructions:\n'
                 '1. Whisk the flour, sugar, baking powder and salt together.\n'
                 '2. In another bowl, mix the milk, egg and melted butter.\n'
                 '3. Stir the wet into the dry until just combined. Lumps are fine.\n'
                 '4. Ladle onto a hot greased griddle and flip when the edges look '
                 'dry.\n'
                 '5. Serve with syrup or fruit.\n'},
 {'summary': 'Toast & Jam',
  'category': 'Breakfast',
  'description': 'Ingredients:\n'
                 '- Bread\n'
                 '- Butter\n'
                 '- Jam or honey\n'
                 '\n'
                 'Instructions:\n'
                 '1. Toast the bread until golden.\n'
                 '2. Spread with butter, then jam or honey.\n'},
 {'summary': 'Oatmeal',
  'category': 'Breakfast',
  'description': 'Ingredients:\n'
                 '- 1 cup quick oats\n'
                 '- 2 cups milk or water\n'
                 '- Pinch of salt\n'
                 '- Brown sugar or maple syrup\n'
                 '- Raisins or chopped apple (optional)\n'
                 '\n'
                 'Instructions:\n'
                 '1. Bring the milk or water and salt to a simmer.\n'
                 '2. Stir in the oats and cook for about 2 minutes, stirring.\n'
                 '3. Sweeten to taste and add fruit.\n'},
 {'summary': 'Fruit Smoothie',
  'category': 'Breakfast',
  'description': 'Ingredients:\n'
                 '- 1 cup frozen mixed fruit\n'
                 '- 1 banana\n'
                 '- 1 cup yogurt\n'
                 '- 1/2 cup milk or juice\n'
                 '\n'
                 'Instructions:\n'
                 '1. Put everything in a blender.\n'
                 '2. Blend until smooth, adding a splash more liquid if it is too '
                 'thick.\n'
                 '3. Pour into glasses and serve.\n'},
 {'summary': 'Grilled Cheese',
  'category': 'Lunch',
  'description': 'Ingredients:\n'
                 '- Bread\n'
                 '- Sliced cheese\n'
                 '- Butter\n'
                 '\n'
                 'Instructions:\n'
                 '1. Butter one side of each slice of bread.\n'
                 '2. Put cheese between the unbuttered sides.\n'
                 '3. Cook in a pan on medium until golden, then flip and cook the '
                 'other side.\n'
                 '4. Cut in half and serve.\n'},
 {'summary': 'Turkey Sandwich',
  'category': 'Lunch',
  'description': 'Ingredients:\n'
                 '- Sandwich bread\n'
                 '- Sliced turkey\n'
                 '- Lettuce\n'
                 '- Tomato\n'
                 '- Mayonnaise or mustard\n'
                 '\n'
                 'Instructions:\n'
                 '1. Spread mayonnaise or mustard on the bread.\n'
                 '2. Layer turkey, lettuce and tomato.\n'
                 '3. Close, cut and serve.\n'},
 {'summary': 'Quesadillas',
  'category': 'Lunch',
  'description': 'Ingredients:\n'
                 '- Flour tortillas\n'
                 '- Shredded cheese\n'
                 '- Cooked chicken or black beans (optional)\n'
                 '- Salsa\n'
                 '- Sour cream\n'
                 '\n'
                 'Instructions:\n'
                 '1. Sprinkle cheese and any fillings over half of a tortilla and fold '
                 'it over.\n'
                 '2. Cook in a dry pan on medium for 2 to 3 minutes a side, until the '
                 'cheese melts.\n'
                 '3. Cut into wedges and serve with salsa and sour cream.\n'},
 {'summary': 'Tomato Soup',
  'category': 'Lunch',
  'description': 'Ingredients:\n'
                 '- 1 tbsp olive oil\n'
                 '- 1 small onion, chopped\n'
                 '- 1 clove garlic\n'
                 '- 1 can (28 oz) crushed tomatoes\n'
                 '- 2 cups broth\n'
                 '- Salt and pepper\n'
                 '- Splash of cream (optional)\n'
                 '\n'
                 'Instructions:\n'
                 '1. Soften the onion and garlic in the oil for 5 minutes.\n'
                 '2. Add the tomatoes and broth and simmer for 15 minutes.\n'
                 '3. Blend until smooth, season, and stir in cream if you like.\n'},
 {'summary': 'Pasta Salad',
  'category': 'Lunch',
  'description': 'Ingredients:\n'
                 '- 8 oz short pasta\n'
                 '- 1 cup cherry tomatoes, halved\n'
                 '- 1 cucumber, diced\n'
                 '- 1/2 cup Italian dressing\n'
                 '- Grated parmesan\n'
                 '\n'
                 'Instructions:\n'
                 '1. Cook the pasta, then rinse under cold water and drain.\n'
                 '2. Toss with the vegetables and dressing.\n'
                 '3. Top with parmesan and chill until lunch.\n'},
 {'summary': 'Leftovers', 'category': 'Lunch', 'description': ''},
 {'summary': 'Tacos',
  'category': 'Dinner',
  'description': 'Ingredients:\n'
                 '- 1 lb ground beef or turkey\n'
                 '- 1 packet taco seasoning\n'
                 '- Taco shells or small tortillas\n'
                 '- Shredded lettuce\n'
                 '- Shredded cheese\n'
                 '- Diced tomato\n'
                 '- Salsa\n'
                 '\n'
                 'Instructions:\n'
                 '1. Brown the meat in a skillet and drain the fat.\n'
                 '2. Add the seasoning and a little water and simmer for 5 minutes.\n'
                 '3. Warm the shells.\n'
                 '4. Set out the toppings and let everyone build their own.\n'},
 {'summary': 'Spaghetti',
  'category': 'Dinner',
  'description': 'Ingredients:\n'
                 '- 1 lb spaghetti\n'
                 '- 1 jar marinara sauce\n'
                 '- 1/2 lb ground beef or Italian sausage (optional)\n'
                 '- Grated parmesan\n'
                 '\n'
                 'Instructions:\n'
                 '1. Boil the spaghetti in salted water until tender.\n'
                 '2. Brown the meat, if using, then add the sauce and heat through.\n'
                 '3. Drain the pasta and toss it with the sauce.\n'
                 '4. Serve with parmesan.\n'},
 {'summary': 'Sheet Pan Chicken',
  'category': 'Dinner',
  'description': 'Ingredients:\n'
                 '- 1 1/2 lb chicken thighs\n'
                 '- 1 lb baby potatoes, halved\n'
                 '- 2 cups broccoli florets\n'
                 '- 2 tbsp olive oil\n'
                 '- 1 tsp garlic powder\n'
                 '- Salt and pepper\n'
                 '\n'
                 'Instructions:\n'
                 '1. Heat the oven to 425°F (220°C).\n'
                 '2. Toss everything with the oil and seasonings on a sheet pan.\n'
                 '3. Roast for 30 to 35 minutes, until the chicken is cooked '
                 'through.\n'},
 {'summary': 'Fried Rice',
  'category': 'Dinner',
  'description': 'Ingredients:\n'
                 '- 3 cups cooked rice, cold\n'
                 '- 2 eggs\n'
                 '- 1 cup frozen peas and carrots\n'
                 '- 2 green onions, sliced\n'
                 '- 2 tbsp soy sauce\n'
                 '- 1 tbsp oil\n'
                 '\n'
                 'Instructions:\n'
                 '1. Scramble the eggs in the oil and set them aside.\n'
                 '2. Stir-fry the vegetables for 2 minutes.\n'
                 '3. Add the rice and soy sauce and cook until hot.\n'
                 '4. Fold the eggs and green onions back in.\n'},
 {'summary': 'Homemade Pizza',
  'category': 'Dinner',
  'description': 'Ingredients:\n'
                 '- 1 ball pizza dough\n'
                 '- 1/2 cup pizza sauce\n'
                 '- 2 cups shredded mozzarella\n'
                 '- Toppings you like\n'
                 '\n'
                 'Instructions:\n'
                 '1. Heat the oven to 475°F (245°C).\n'
                 '2. Stretch the dough onto an oiled pan.\n'
                 '3. Spread the sauce, add cheese and toppings.\n'
                 '4. Bake for 12 to 15 minutes, until the crust is browned.\n'},
 {'summary': 'Takeout', 'category': 'Dinner', 'description': ''},
 {'summary': 'Eat Out', 'category': 'Dinner', 'description': ''},
 {'summary': 'Yogurt',
  'category': 'Snack',
  'description': 'Ingredients:\n'
                 '- Yogurt\n'
                 '- Granola\n'
                 '- Honey\n'
                 '- Berries\n'
                 '\n'
                 'Instructions:\n'
                 '1. Spoon yogurt into a bowl.\n'
                 '2. Top with granola, berries and a drizzle of honey.\n'},
 {'summary': 'Apple Slices & Peanut Butter',
  'category': 'Snack',
  'description': 'Ingredients:\n'
                 '- Apples\n'
                 '- Peanut butter or another nut-free spread\n'
                 '\n'
                 'Instructions:\n'
                 '1. Core and slice the apples.\n'
                 '2. Serve with a spoonful of spread for dipping.\n'},
 {'summary': 'Popcorn',
  'category': 'Snack',
  'description': 'Ingredients:\n'
                 '- 1/3 cup popcorn kernels\n'
                 '- 1 tbsp oil\n'
                 '- Salt\n'
                 '- Melted butter (optional)\n'
                 '\n'
                 'Instructions:\n'
                 '1. Heat the oil with a few kernels in a covered pot until they pop.\n'
                 '2. Add the rest of the kernels, cover, and shake now and then.\n'
                 '3. When popping slows, take it off the heat. Season with salt and '
                 'butter.\n'},
 {'summary': 'Trail Mix',
  'category': 'Snack',
  'description': 'Ingredients:\n'
                 '- Nuts or seeds\n'
                 '- Raisins or dried cranberries\n'
                 '- Pretzels\n'
                 '- Chocolate chips\n'
                 '\n'
                 'Instructions:\n'
                 '1. Mix equal handfuls of everything in a bowl.\n'
                 '2. Portion into small bags or containers.\n'}]
